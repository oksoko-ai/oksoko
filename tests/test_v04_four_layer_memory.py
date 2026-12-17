"""Offline integration tests for owner-scoped memory controls."""

from __future__ import annotations

import io
import json
import os
import sqlite3
import stat
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import patch

from oksoko.adapters.fake import FakeAdapter, FakeScriptStep
from oksoko.adapters.registry import AdapterRegistry
from oksoko.cli import main as cli_main
from oksoko.config import GlobalConfig, resolve_paths
from oksoko.conversation import ConversationError, ConversationService
from oksoko.core import OksokoEngine, PolicyViolationError
from oksoko.mcp_server import OksokoMCPServer
from oksoko.memory import MemoryConflictError
from oksoko.models import Mode, TaskStatus, WorkspaceType
from oksoko.security import SecurityError
from oksoko.work import WorkService


class FourLayerMemoryTests(unittest.TestCase):
    def setUp(self) -> None:
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.paths = resolve_paths(self.root / "private")
        self.adapter = FakeAdapter("fixture")
        self.engine = self.reopen()
        self.a, self.b = self.root / "alpha", self.root / "beta"
        self.a.mkdir()
        self.b.mkdir()
        self.alpha = self.engine.init_project(self.a, workspace_type=WorkspaceType.DEVELOPMENT)
        self.beta = self.engine.init_project(self.b, workspace_type=WorkspaceType.RESEARCH)

    def reopen(self) -> OksokoEngine:
        return OksokoEngine(paths=self.paths, registry=AdapterRegistry([self.adapter]),
                            config=GlobalConfig(allowed_providers=[self.adapter.name], max_retries=0))

    def cli(self, engine: OksokoEngine, *args: str, expected: int = 0):
        output, errors = io.StringIO(), io.StringIO()
        with redirect_stdout(output), redirect_stderr(errors):
            result = cli_main(["--json", *args], engine=engine)
        self.assertEqual(result, expected, errors.getvalue())
        return json.loads(output.getvalue()) if expected == 0 else errors.getvalue()

    def test_cli_personal_and_workspace_actions_persist_across_restarts(self) -> None:
        cases = [("personal", ()), ("workspace", ("--project", str(self.a)))]
        for layer, options in cases:
            with self.subTest(layer=layer):
                command = (*options, "memory")
                version = self.cli(self.reopen(), *command, "set", layer, "topic", "initial")["version"]
                entry = self.cli(self.reopen(), *command, "view", layer, "topic")
                self.assertEqual(entry["value"], "initial")
                self.assertEqual(entry["version"], version)
                self.cli(self.reopen(), *command, "set", layer, "topic", "edited", "--expected-version", version)
                self.assertEqual(self.cli(self.reopen(), *command, "list", layer)["entries"][0]["value"], "edited")
                self.assertEqual(self.cli(self.reopen(), *command, "export", layer)["entries"][0]["value"], "edited")
                self.assertIn("confirmation", self.cli(self.reopen(), *command, "delete", layer, "topic", expected=1))
                self.cli(self.reopen(), *command, "delete", layer, "topic", "--confirm")
                self.assertEqual(self.cli(self.reopen(), *command, "export", layer)["entries"], [])

        database = self.paths.data_dir / "memory.db"
        self.assertEqual(stat.S_IMODE(database.stat().st_mode), 0o600)
        with closing(sqlite3.connect(database)) as connection:
            self.assertEqual(connection.execute("PRAGMA journal_mode").fetchone(), ("wal",))

    def test_workspace_binding_and_entry_lookup_refuse_other_workspace(self) -> None:
        entry = self.engine.set_memory("workspace", "beta-only", "private beta", project_path=self.b)
        with self.assertRaises(KeyError):
            self.engine.get_memory("workspace", entry["id"], project_path=self.a)
        with self.assertRaises(MemoryConflictError):
            self.engine.set_memory("workspace", entry["id"], "attempted update", project_path=self.a,
                                   expected_version=entry["version"])
        with self.assertRaises(KeyError):
            self.engine.delete_memory("workspace", entry["id"], project_path=self.a, confirm=True)

        for operation in (
            lambda: self.engine.get_memory("workspace", entry["id"], project_path=self.b,
                                           workspace_id=self.alpha.project_id),
            lambda: self.engine.set_memory("workspace", entry["id"], "incorrect", project_path=self.b,
                                           workspace_id=self.alpha.project_id, expected_version=entry["version"]),
            lambda: self.engine.delete_memory("workspace", entry["id"], project_path=self.b,
                                              workspace_id=self.alpha.project_id, confirm=True),
        ):
            with self.assertRaises(PolicyViolationError):
                operation()
        self.assertEqual(self.engine.get_memory("workspace", entry["id"], project_path=self.b), entry)
        self.assertEqual(self.engine.export_memory("workspace", project_path=self.a), [])

    def test_concurrent_edits_use_compare_and_swap_and_versions_survive_recreation(self) -> None:
        original = self.engine.set_memory("workspace", "decision", "first", project_path=self.a)
        barrier = threading.Barrier(2)

        def edit(engine: OksokoEngine, text: str) -> dict | None:
            barrier.wait(timeout=2)
            try:
                return engine.set_memory("workspace", "decision", text, project_path=self.a,
                                         expected_version=original["version"])
            except MemoryConflictError:
                return None

        first, second = self.reopen(), self.reopen()
        with ThreadPoolExecutor(max_workers=2) as pool:
            edits = [pool.submit(edit, first, "one"), pool.submit(edit, second, "two")]
        winner, = [entry for future in edits if (entry := future.result()) is not None]
        self.assertEqual(self.reopen().get_memory("workspace", "decision", project_path=self.a), winner)
        with self.assertRaises(MemoryConflictError):
            self.engine.set_memory("workspace", "decision", "blind overwrite", project_path=self.a)
        self.engine.delete_memory("workspace", "decision", project_path=self.a, confirm=True)
        recreated = self.engine.set_memory("workspace", "decision", "new", project_path=self.a)
        self.assertNotEqual(recreated["version"], winner["version"])
        with self.assertRaises(MemoryConflictError):
            self.engine.set_memory("workspace", "decision", "stale", project_path=self.a,
                                   expected_version=winner["version"])

    def test_prompt_consent_deletion_and_redaction(self) -> None:
        person, decision = "Favorite landmark is Enceladus", "Use the lavender schema"
        self.engine.set_memory("personal", "preference", person)
        self.engine.set_memory("personal", "password", "opaque-fixture-secret")
        self.engine.set_memory("workspace", "decision", decision + " API_KEY=dummy-fixture-key", project_path=self.a)
        self.engine.set_memory("workspace", "decision", "Other workspace only", project_path=self.b)
        self.assertNotIn("opaque-fixture-secret", str(self.engine.export_memory("personal")))
        self.assertNotIn("dummy-fixture-key", str(self.engine.export_memory("workspace", project_path=self.a)))
        self.assertIn(decision, str(self.engine.export_memory("workspace", project_path=self.a)))

        for consent in (False, True, False):
            self.adapter.enqueue(FakeScriptStep(stdout=person if consent else "Run completed"))
            options = ("--include-personal-memory",) if consent else ()
            response = self.cli(self.reopen(), "--project", str(self.a), "run", "Run the task", *options)
            self.assertEqual(response["status"], TaskStatus.SUCCEEDED.value)
            prompt = self.adapter.calls[-1].prompt
            self.assertEqual(person in prompt, consent)
            self.assertIn(decision, prompt)
            for value in ("Other workspace only", "opaque-fixture-secret", "dummy-fixture-key"):
                self.assertNotIn(value, prompt)

        self.engine.delete_memory("personal", "preference", confirm=True)
        self.engine.delete_memory("workspace", "decision", project_path=self.a, confirm=True)
        reopened = self.reopen()
        reopened.run_managed_task(project_path=self.a, prompt="Fresh run", include_personal_memory=True)
        prompt = self.adapter.calls[-1].prompt
        exports = reopened.export_memory("personal") + reopened.export_memory("workspace", project_path=self.a)
        for deleted in (person, decision, "dummy-fixture-key"):
            self.assertNotIn(deleted, prompt)
            self.assertNotIn(deleted, str(exports))
        self.assertTrue(any(entry["id"].startswith("checkpoint:") for entry in exports))

    def test_conversation_clear_is_scoped_and_removes_turns_and_derived_context(self) -> None:
        service = ConversationService(self.engine)
        chat = service.create_chat(workspace_id=self.beta.project_id)["id"]
        self.adapter.enqueue(FakeScriptStep(stdout="Old reply. password=fixture-chat-password"))
        service.send(chat, "Old conversation turn", "first", workspace_id=self.beta.project_id)
        work = WorkService(service, start=False)
        job = work.submit(chat, {"text": "Old work request", "mode": "analysis", "request_id": "old-work",
                                 "workspace_id": self.beta.project_id})
        with service._database() as connection:
            connection.execute("UPDATE panel_work SET status = 'succeeded', result = ? WHERE id = ?",
                               ("Old derived result", job["id"]))
            connection.execute(
                "INSERT INTO work_context(chat_id, work_id, request, result) VALUES (?, ?, ?, ?)",
                (chat, job["id"], "Old work request", "Old derived result"),
            )
        reopened = self.reopen()
        self.assertEqual(reopened.list_memory("conversation", project_path=self.a), [])
        with self.assertRaises(KeyError):
            reopened.get_memory("conversation", chat, project_path=self.a)
        with self.assertRaises(ConversationError):
            reopened.delete_memory("conversation", chat, project_path=self.a, confirm=True)
        exported = reopened.export_memory("conversation", project_path=self.b)[0]
        self.assertIn("Old conversation turn", exported["context"])
        self.assertIn("Old derived result", exported["context"])
        self.assertNotIn("fixture-chat-password", str(exported))

        reopened.delete_memory("conversation", chat, project_path=self.b, confirm=True)
        reopened = self.reopen()
        cleared = reopened.export_memory("conversation", project_path=self.b)[0]
        self.assertEqual((cleared["title"], cleared["messages"], cleared["context"]), ("New chat", [], ""))
        new_service = ConversationService(reopened)
        with self.assertRaises(ConversationError):
            new_service.send(chat, "Old conversation turn", "first", workspace_id=self.beta.project_id)
        new_service.send(chat, "Start fresh", "second", workspace_id=self.beta.project_id)
        for deleted in ("Old conversation turn", "Old reply", "Old derived result"):
            self.assertNotIn(deleted, self.adapter.calls[-1].prompt)
        general = new_service.create_chat()["id"]
        new_service.send(general, "General conversation turn", "general")
        general_export, = reopened.export_memory("conversation")
        self.assertIn("General conversation turn", general_export["context"])

    def test_runtime_state_pending_work_and_manual_notes_survive_deletion(self) -> None:
        notes = self.a / "devam.md"
        original = b"Manual notes\npassword=fixture-notes-password\n"
        notes.write_bytes(original)
        lease = self.engine.store.create_director_session(self.alpha.project_id, self.adapter.name, Mode.SOLO)
        binding = {"project_id": self.alpha.project_id, "owner_fingerprint": "fixture-owner",
                   "worker_profile": self.adapter.name, "request_sha256": "fixture-digest"}
        job = self.engine.store.reserve_external_job(**binding, request_id="job")
        _, claimed = self.engine.store.claim_external_job(**binding, job_id=job["job_id"])
        self.assertTrue(claimed)
        operational = self.engine.export_memory("operational", project_path=self.a)
        state, = operational
        self.assertEqual(state["lease"]["session_id"], lease.session_id)
        self.assertEqual(state["external_jobs"][0]["status"], "claimed")
        self.assertEqual(self.engine.export_memory("operational", project_path=self.b)[0]["external_jobs"], [])
        self.assertIn("Manual notes", str(self.engine.export_memory("workspace", project_path=self.a)))
        self.assertNotIn("fixture-notes-password", str(self.engine.export_memory("workspace", project_path=self.a)))
        for layer, entry_id in (("workspace", "devam.md"), ("operational", "state")):
            with self.assertRaises(SecurityError):
                self.engine.delete_memory(layer, entry_id, project_path=self.a, confirm=True)
        self.engine.set_memory("workspace", "note", "removable", project_path=self.a)
        self.engine.delete_memory("workspace", "note", project_path=self.a, confirm=True)
        self.assertEqual(self.reopen().export_memory("operational", project_path=self.a), operational)
        self.assertEqual(notes.read_bytes(), original)

        conversations = ConversationService(self.engine)
        chat = conversations.create_chat()["id"]
        work = WorkService(conversations, start=False)
        self.addCleanup(work.close)
        queued = work.submit(chat, {"text": "queued request", "request_id": "queued", "mode": "analysis"})
        with self.assertRaisesRegex(ConversationError, "pending or active"):
            self.engine.delete_memory("conversation", chat, confirm=True)
        self.assertEqual(work.get(queued["id"])["status"], "queued")

    def test_control_context_and_mcp_workspace_type(self) -> None:
        with patch.dict(os.environ, {"OKSOKO_MANAGED_ROLE": "worker"}):
            with self.assertRaises(PolicyViolationError):
                self.engine.list_memory("personal")
            self.assertIn("Managed workers", self.cli(self.engine, "memory", "list", "personal", expected=1))

        def read_memory(path: Path) -> dict:
            server = OksokoMCPServer(self.engine, bound_project_path=path)
            server.handle_message({"jsonrpc": "2.0", "id": 1, "method": "initialize"})
            response = server.handle_message({
                "jsonrpc": "2.0", "id": 2, "method": "tools/call",
                "params": {"name": "oksoko_read_memory", "arguments": {"project_path": str(path)}},
            })["result"]
            self.assertFalse(response["isError"], response)
            return json.loads(response["content"][0]["text"])

        (self.a / "devam.md").write_text("Development notes", encoding="utf-8")
        (self.b / "devam.md").write_text("Never read in research", encoding="utf-8")
        self.assertEqual(read_memory(self.a)["devam_md"], "Development notes")
        self.engine.run_managed_task(project_path=self.b, prompt="Create a research checkpoint")
        with patch.object(self.engine.memory, "read", side_effect=AssertionError("unexpected devam.md read")):
            result = read_memory(self.b)
        self.assertEqual(result["devam_md"], "")
        self.assertEqual(result["checkpoint"]["project_id"], self.beta.project_id)
