"""Exercise source policy revocation at a committed, still-closed launch gate."""

from __future__ import annotations

import os
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, contextmanager
from pathlib import Path
from unittest.mock import patch

from oksoko.adapters.fake import FakeAdapter, FakeScriptStep
from oksoko.adapters.registry import AdapterRegistry
from oksoko.config import GlobalConfig, resolve_paths
from oksoko.conversation import ConversationError, ConversationService
from oksoko.core import OksokoEngine
from oksoko.models import RoutingPolicy
from oksoko.store import StateStore
from oksoko.work import WorkService


class SourcePolicyRaceTests(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        folders = root / "folders"
        self.source = folders / "source"
        other = folders / "other"
        self.source.mkdir(parents=True)
        (self.source / "notes.txt").write_text("Fixture project evidence", encoding="utf-8")
        other.mkdir()
        self.enterContext(patch.dict(os.environ, {"OKSOKO_WEB_PROJECT_ROOT": str(folders)}))
        self.adapter = FakeAdapter("scoped", dynamic_handler=lambda request, _: FakeScriptStep(
            stdout='{"steps":["Inspect context","Identify risks"]}' if request.working_dir.name == "plan"
            else "Fixture report"))
        self.engine = OksokoEngine(
            paths=resolve_paths(root / "state"), registry=AdapterRegistry([self.adapter]),
            config=GlobalConfig(allowed_providers=[self.adapter.name], max_retries=0),
        )
        self.project = self.engine.init_project(self.source)
        self.other_project = self.engine.init_project(other)
        self.conversations = ConversationService(self.engine)
        self.work = self.enterContext(closing(WorkService(self.conversations, start=False)))
        self.scope = {"workspace_id": self.project.project_id}
        self.chat = self.conversations.create_chat(**self.scope)

    def assert_revocation_waits(self, run, change_policy, *, worker=False):
        store = self.engine.store
        writer = StateStore(store.db_path, create=False)
        authorize = store.authorize_attempt_launch
        startup_lock = writer._startup_lock
        paused = threading.Event()
        release = threading.Event()
        gate_released = threading.Event()
        writer_waiting_or_finished = threading.Event()
        writer_finished = threading.Event()
        attempt = None

        @contextmanager
        def observe_writer_lock(project_id):
            if project_id == self.project.project_id:
                writer_waiting_or_finished.set()
            with startup_lock(project_id):
                yield

        def pause_at_gate(attempt_id, launch, *args, **kwargs):
            if worker:
                with closing(store._connect()) as conn:
                    task = conn.execute(
                        """SELECT t.parent_task_id FROM tasks t JOIN attempts a ON t.task_id = a.task_id
                           WHERE a.attempt_id = ?""", (attempt_id,),
                    ).fetchone()
                if task["parent_task_id"] is None:
                    return authorize(attempt_id, launch, *args, **kwargs)

            def wait_before_release():
                nonlocal attempt
                if not paused.is_set():
                    attempt = attempt_id
                    paused.set()
                    if not release.wait(10):
                        raise TimeoutError("Fixture did not release the launch gate")
                    launch()
                    gate_released.set()
                else:
                    launch()

            return authorize(attempt_id, wait_before_release, *args, **kwargs)

        def revoke():
            try:
                return change_policy(writer), gate_released.is_set()
            finally:
                writer_finished.set()
                writer_waiting_or_finished.set()

        with (patch.object(store, "authorize_attempt_launch", side_effect=pause_at_gate),
              patch.object(writer, "_startup_lock", side_effect=observe_writer_lock),
              ThreadPoolExecutor(max_workers=2) as pool):
            launch_future = pool.submit(run)
            try:
                self.assertTrue(paused.wait(15), "Launch did not reach the committed grant")
                with closing(writer._connect()) as conn:
                    grant = conn.execute(
                        "SELECT launch_authorized, launch_acknowledged FROM attempts WHERE attempt_id = ?",
                        (attempt,),
                    ).fetchone()
                self.assertEqual(tuple(grant), (1, 0))
                revocation = pool.submit(revoke)
                self.assertTrue(writer_waiting_or_finished.wait(5), "Writer did not reach the source policy update")
                self.assertFalse(writer_finished.wait(0.2), "Revocation finished before the provider gate opened")
                updated = writer.update_project_settings(self.other_project.project_id, auto_failover=False)
                self.assertFalse(updated.auto_failover)
                self.assertEqual(writer.get_project(self.project.project_id), self.project)
            finally:
                release.set()
            project, gate_open = revocation.result(timeout=8)
            self.assertTrue(gate_open)
            return launch_future.result(timeout=8), project

    def test_chat_allowlist_update_waits_for_provider_start(self):
        def send(request_id):
            return self.conversations.send(self.chat["id"], "Discuss the project", request_id, **self.scope)

        _, project = self.assert_revocation_waits(
            lambda: send("chat"),
            lambda store: store.update_project_settings(self.project.project_id, allowed_providers=[]),
        )
        self.assertEqual(project.allowed_providers, [])
        with self.assertRaises(ConversationError):
            send("next-chat")
        self.assertEqual(len(self.adapter.calls), 1)
        self.assertIn("read-only copy of the project", self.adapter.calls[0].prompt)

    def test_reregistration_waits_for_scoped_team_member_start(self):
        self.work.submit(self.chat["id"], {
            **self.scope, "mode": "analysis", "text": "Review the discussion", "request_id": "team",
        })
        claimed = self.work._claim()
        approval = (
            self.engine.store.recorded_project_directory_identity(self.project.project_id, self.source),
            StateStore.project_approval_state(self.project),
        )
        _, project = self.assert_revocation_waits(
            lambda: self.work._run(claimed),
            lambda store: store.register_project(
                self.source, allowed_providers=[self.adapter.name], routing_policy=RoutingPolicy.LOCAL_ONLY,
                approved_workspace=approval,
            ),
            worker=True,
        )
        self.assertEqual(project.routing_policy, RoutingPolicy.LOCAL_ONLY)

    def test_registered_folder_policy_waits_for_project_free_job_start(self):
        job = self.work.submit(None, {
            "mode": "shadow", "text": "Review the project", "request_id": "folder", "folder": "source",
        })
        claimed = self.work._claim()
        _, project = self.assert_revocation_waits(
            lambda: self.work._run(claimed),
            lambda store: store.update_project_settings(self.project.project_id, routing_policy=RoutingPolicy.LOCAL_ONLY),
        )
        self.assertEqual(project.routing_policy, RoutingPolicy.LOCAL_ONLY)
        self.assertEqual(self.work.get(job["id"])["status"], "succeeded")
