"""Offline conversation service tests using the managed engine and a fake adapter."""

from __future__ import annotations

import sqlite3
import stat
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from oksoko.adapters.agy import AgyAdapter
from oksoko.adapters.codex import CodexAdapter
from oksoko.adapters.fake import FakeAdapter, FakeScriptStep
from oksoko.adapters.registry import AdapterRegistry
from oksoko.billing import BillingEvidence
from oksoko.config import GlobalConfig, resolve_paths
from oksoko.conversation import (
    MAX_CONTEXT_TURNS,
    MAX_MESSAGE_BYTES,
    ConversationError,
    ConversationService,
    is_conversation_project,
)
from oksoko.core import OksokoEngine
from oksoko.models import ErrorKind, Mode, PermissionScope, TaskStatus, WorkspaceType


class ConversationTests(unittest.TestCase):
    def setUp(self) -> None:
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.paths = resolve_paths(self.root)
        self.adapter = FakeAdapter("fixture")

    def service(self, *, allowed: list[str] | None = None) -> ConversationService:
        config = GlobalConfig(
            allowed_providers=[self.adapter.name] if allowed is None else allowed,
            max_retries=0,
        )
        engine = OksokoEngine(
            paths=self.paths, registry=AdapterRegistry([self.adapter]), config=config,
        )
        return ConversationService(engine)

    def assert_error(self, status: int, operation, *args) -> ConversationError:
        with self.assertRaises(ConversationError) as caught:
            operation(*args)
        self.assertEqual(caught.exception.status, status)
        return caught.exception

    def test_repeated_creation_with_a_chosen_id_finds_the_same_chat(self) -> None:
        service = self.service()
        chosen = "0123456789abcdef" * 2
        first = service.create_chat(chat_id=chosen)
        self.assertEqual((first["id"], service.create_chat(chat_id=chosen)), (chosen, first))
        service.send(chosen, "Hello", "first")
        self.assertEqual(len(service.create_chat(chat_id=chosen)["messages"]), 2)
        self.assertEqual([chat["id"] for chat in service.list_chats()], [chosen])
        with patch.object(service, "status", return_value={"status": "setup_required", "providers": []}):
            self.assertEqual(service.create_chat(chat_id=chosen)["id"], chosen)
            with self.assertRaises(ConversationError) as refused:
                service.create_chat(chat_id="f" * 32)
            self.assertEqual(refused.exception.status, 503)
        for invalid in ("", "0" * 31, "G" * 32, chosen + "\n", "../" + chosen[3:]):
            with self.subTest(invalid=invalid), self.assertRaisesRegex(ConversationError, "Invalid conversation ID"):
                service.create_chat(chat_id=invalid)

    def test_lazy_private_projects_and_ordered_persistent_redacted_history(self) -> None:
        service = self.service()
        self.assertEqual(service.status(), {"status": "ready", "providers": ["fixture"]})
        self.assertEqual(service.list_chats(), [])
        first = service.create_chat()
        second = service.create_chat()
        self.assertRegex(first["id"], r"^[0-9a-f]{32}$")
        self.assertEqual(first["messages"], [])
        self.assertEqual(service.engine.store.list_projects(), [])

        self.adapter.enqueue(FakeScriptStep(stdout="Yanıt. password=fake-response-value"))
        first = service.send(first["id"], "Merhaba 🌿 API_KEY=fake-input-value", "first")
        self.assertEqual([message["role"] for message in first["messages"]], ["user", "assistant"])
        self.assertIn("Merhaba 🌿", first["messages"][0]["text"])
        self.assertIn("Yanıt.", first["messages"][1]["text"])
        self.assertNotIn("fake-input-value", self.adapter.calls[0].prompt)
        self.assertNotIn("fake-input-value", str(first))
        self.assertNotIn("fake-response-value", str(first))

        service.send(second["id"], "別の会話", "first")
        self.assertNotIn("Merhaba", self.adapter.calls[-1].prompt)
        self.assertNotIn("Yanıt", self.adapter.calls[-1].prompt)
        self.assertNotEqual(self.adapter.calls[0].working_dir, self.adapter.calls[1].working_dir)

        reopened = self.service()
        self.assertEqual(reopened.get_chat(first["id"]), first)
        self.assertEqual([summary["id"] for summary in reopened.list_chats()], [second["id"], first["id"]])
        self.assertEqual(set(reopened.list_chats()[0]), {"id", "title", "updated_at"})
        count = len(self.adapter.calls)
        self.assert_error(409, reopened.send, first["id"], "Different body", "first")
        self.assertEqual(len(self.adapter.calls), count)
        self.assertEqual(reopened.send(first["id"], "Devam edelim", "second")["title"], first["title"])
        self.assertIn("Merhaba", self.adapter.calls[-1].prompt)
        self.assertNotIn("別の会話", self.adapter.calls[-1].prompt)

        projects = reopened.engine.store.list_projects()
        self.assertEqual(len(projects), 2)
        for project in projects:
            self.assertEqual(project.workspace_type, WorkspaceType.GENERAL_CHAT)
            self.assertFalse(project.auto_resume)
            self.assertTrue(is_conversation_project(project.canonical_path, self.paths))
            self.assertEqual(stat.S_IMODE(Path(project.canonical_path).stat().st_mode), 0o700)
        self.assertFalse(is_conversation_project(self.paths.state_dir / "general_chat_other", self.paths))
        for call in self.adapter.calls:
            self.assertEqual(call.permission_scope, PermissionScope.CHAT_ONLY)
            self.assertFalse(call.allow_paid_api_fallback)
        for task in reopened.engine.store.list_tasks(project_id=projects[0].project_id):
            self.assertEqual(task.mode, Mode.CHAT)
        db = self.paths.data_dir / "conversations" / "history.db"
        self.assertEqual(stat.S_IMODE(db.stat().st_mode), 0o600)
        self.assertNotIn(b"fake-input-value", db.read_bytes())
        self.assertNotIn(b"fake-response-value", db.read_bytes())

    def test_project_free_chat_skips_adapters_that_need_a_git_checkout(self) -> None:
        service = self.service(allowed=["agy", self.adapter.name])
        service.engine.registry.register(AgyAdapter())
        self.assertEqual(service.status(), {"status": "ready", "providers": [self.adapter.name]})
        chat = service.create_chat()
        service.send(chat["id"], "Hello", "project-free")
        workspace, = service.engine.store.list_projects()
        self.assertEqual(workspace.allowed_providers, [self.adapter.name])

    def test_no_service_missing_login_and_paid_provider(self) -> None:
        service = self.service(allowed=["missing"])
        self.assertEqual(service.status(), {"status": "setup_required", "providers": []})
        self.assert_error(503, service.create_chat)
        self.assertEqual(service.list_chats(), [])

        self.adapter = FakeAdapter("fixture", authenticated=False)
        service = self.service()
        self.assertEqual(service.status()["status"], "ready")
        chat = service.create_chat()
        error = self.assert_error(503, service.send, chat["id"], "Hello", "unauthenticated")
        self.assertIn("login", str(error))
        self.assertEqual(self.adapter.calls, [])
        self.assertEqual(service.get_chat(chat["id"]), chat)

        self.adapter = FakeAdapter("fixture", billing=BillingEvidence("paid_api", "Fixture", "fixture"))
        service = self.service()
        self.assert_error(503, service.send, chat["id"], "Hello", "paid")
        self.assertEqual(self.adapter.calls, [])
        self.assertEqual(service.get_chat(chat["id"]), chat)

    def test_failed_and_empty_replies_leave_history_unchanged(self) -> None:
        self.adapter.enqueue(FakeScriptStep(returncode=1, stderr="private provider diagnostic"))
        self.adapter.enqueue(FakeScriptStep(stdout="  "))
        service = self.service()
        chat = service.create_chat()
        error = self.assert_error(502, service.send, chat["id"], "Do not save", "failure")
        self.assertNotIn("private provider diagnostic", str(error))
        self.assertEqual(service.get_chat(chat["id"]), chat)
        self.assert_error(409, service.send, chat["id"], "Do not save", "failure")
        error = self.assert_error(502, service.send, chat["id"], "Do not save", "empty")
        self.assertIn("empty reply", str(error))
        self.assertEqual(service.get_chat(chat["id"]), chat)

    def test_history_update_is_atomic(self) -> None:
        service = self.service()
        chat = service.create_chat()
        db = self.paths.data_dir / "conversations" / "history.db"
        with closing(sqlite3.connect(db)) as connection, connection:
            connection.execute(
                """CREATE TRIGGER fail_update BEFORE UPDATE ON chats
                   BEGIN SELECT RAISE(ABORT, 'test update failure'); END""",
            )
        self.assert_error(500, service.send, chat["id"], "Hello", "first")
        self.assertEqual(service.get_chat(chat["id"]), chat)
        # The same request repeats only the write, also if it fails again.
        self.assert_error(500, service.send, chat["id"], "Hello", "first")
        self.assertEqual(service.get_chat(chat["id"]), chat)
        with closing(sqlite3.connect(db)) as connection, connection:
            connection.execute("DROP TRIGGER fail_update")
        saved = service.send(chat["id"], "Hello", "first")
        self.assertEqual([message["role"] for message in saved["messages"]], ["user", "assistant"])
        self.assertEqual(len(self.adapter.calls), 1)

    def test_codex_events_without_an_assistant_message_are_not_a_reply(self) -> None:
        self.adapter = CodexAdapter()
        service = self.service()
        chat = service.create_chat()
        outcome = SimpleNamespace(
            task=SimpleNamespace(task_id="fixture-task", status=TaskStatus.SUCCEEDED, error_kind=ErrorKind.NONE),
            director_provider="codex",
            final_message=None,
            final_output='{"type":"turn.completed","usage":{}}',
            routing_decision=None,
        )
        with patch.object(service.engine, "run_managed_task", return_value=outcome):
            error = self.assert_error(502, service.send, chat["id"], "Hello", "events")
        self.assertIn("empty reply", str(error))
        self.assertEqual(service.get_chat(chat["id"]), chat)

    def test_another_service_instance_rejects_concurrent_inference(self) -> None:
        entered = threading.Event()
        release = threading.Event()

        def answer(request, call_number):
            entered.set()
            if not release.wait(timeout=8):
                return FakeScriptStep(returncode=1)
            return FakeScriptStep(stdout="Done")

        self.adapter = FakeAdapter("fixture", dynamic_handler=answer)
        service = self.service()
        other_service = ConversationService(service.engine)
        first = service.create_chat()
        second = service.create_chat()
        with ThreadPoolExecutor(max_workers=1) as executor:
            pending = executor.submit(service.send, first["id"], "Hello", "first")
            try:
                self.assertTrue(entered.wait(timeout=5))
                self.assertEqual(other_service.get_chat(first["id"]), first)
                error = self.assert_error(409, other_service.send, second["id"], "Hi", "second")
                self.assertIn("busy", str(error))
            finally:
                release.set()
            self.assertEqual(len(pending.result(timeout=8)["messages"]), 2)
        self.assertEqual(len(other_service.send(second["id"], "Hi", "second")["messages"]), 2)

    def test_context_window_and_input_validation(self) -> None:
        service = self.service()
        chat_id = service.create_chat()["id"]
        for index in range(MAX_CONTEXT_TURNS + 2):
            service.send(chat_id, f"turn-{index}-end", str(index))
        prompt = self.adapter.calls[-1].prompt
        self.assertNotIn("turn-0-end", prompt)
        offsets = [prompt.index(f"turn-{index}-end") for index in range(1, MAX_CONTEXT_TURNS + 2)]
        self.assertEqual(offsets, sorted(offsets))

        for invalid in (" ", "NUL\x00", "\ud800"):
            self.assert_error(400, service.send, chat_id, invalid, "invalid")
        self.assert_error(413, service.send, chat_id, "é" * MAX_MESSAGE_BYTES, "too-long")
        self.assert_error(404, service.send, "../elsewhere", "Hello", "missing")
        self.assertEqual(len(self.adapter.calls), MAX_CONTEXT_TURNS + 2)
