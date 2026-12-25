"""Offline project chat snapshots and Assign work folder selection."""

from __future__ import annotations

import os
import shutil
import subprocess
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

if __package__:
    from . import test_v061_panel_shared_work_ui as panel_fixture
    from . import test_web_conversations as web_fixture
else:
    import test_v061_panel_shared_work_ui as panel_fixture
    import test_web_conversations as web_fixture

from oksoko.adapters.fake import FakeAdapter, FakeScriptStep
from oksoko.adapters.registry import AdapterRegistry
from oksoko.config import GlobalConfig, resolve_paths
from oksoko.conversation import ConversationError, ConversationService
from oksoko.core import OksokoEngine
from oksoko.models import PermissionScope
from oksoko.panel_i18n import translate
from oksoko.work import WorkService


class ProjectChatContextTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.work_root = self.root / "folders"
        self.work_root.mkdir()
        self.enterContext(patch.dict(os.environ, {"OKSOKO_WEB_PROJECT_ROOT": str(self.work_root)}))
        self.free = FakeAdapter("free-fixture")
        self.scoped = FakeAdapter("scoped-fixture")
        self.engine = OksokoEngine(
            paths=resolve_paths(self.root / "oksoko"),
            config=GlobalConfig(allowed_providers=[self.free.name], max_retries=0,
                                sensitive_excludes=["local-only.txt"]),
            registry=AdapterRegistry([self.free, self.scoped]),
        )
        self.service = ConversationService(self.engine)
        self.project_dir = self.root / "project-outside-picker"
        self.project_dir.mkdir()
        self.project = self.engine.init_project(self.project_dir, allowed_providers=[self.scoped.name],
                                                quota_reserves={self.scoped.name: 12})
        self.chat = self.service.create_chat(workspace_id=self.project.project_id)
        self.workspace = self.engine.paths.conversation_workspace_dir / self.chat["id"]

    def send(self, text, request_id):
        return self.service.send(self.chat["id"], text, request_id, workspace_id=self.project.project_id)

    def test_a_message_does_not_cross_a_rebind(self):
        read, done = self.engine.store.get_project_and_directory, []

        def rebind_after_the_first_read(project_id):
            found = read(project_id)
            if not done:
                done.append(self.project_dir.rename(self.root / "old"))
                self.project_dir.mkdir()
                (self.project_dir / "notes.txt").write_text("Fixture", encoding="utf-8")
                self.assertTrue(self.engine.rebind_project(self.project_dir, confirm=True)["rebound"])
            return found

        with patch.object(self.engine.store, "get_project_and_directory", side_effect=rebind_after_the_first_read):
            with self.assertRaises(ConversationError) as refused:
                self.send("Read the notes.", "first")
        self.assertEqual((refused.exception.status, refused.exception.retryable), (409, True))
        self.assertEqual(str(refused.exception), translate("en", "error.chat_directory_changed"))
        self.assertEqual(self.scoped.calls, [])
        with closing(self.engine.store._connect()) as db:
            self.assertIsNone(db.execute("SELECT 1 FROM project_activities").fetchone())
        self.scoped.enqueue(FakeScriptStep(stdout="The notes are read."))
        self.assertEqual(self.send("Read the notes.", "second")["messages"][-1]["text"], "The notes are read.")

    def test_project_turns_use_fresh_filtered_context_and_project_policy(self):
        (self.project_dir / "notes.txt").write_text("First fixture", encoding="utf-8")
        nested = self.project_dir / "docs"
        nested.mkdir()
        (nested / "readme.md").write_text("API_KEY=synthetic-copy-check", encoding="utf-8")
        for name in (".claude", ".codex", ".agent", ".agents", ".gemini", ".agy", ".antigravity", "node_modules"):
            hidden = nested / name
            hidden.mkdir()
            (hidden / "settings.json").write_text("Excluded fixture", encoding="utf-8")
        for name in (".mcp.json", ".env", "credentials.json", "local-only.txt", "AGENTS.md"):
            (nested / name).write_text("Excluded fixture", encoding="utf-8")
        outside = self.root / "outside"
        outside.mkdir()
        (outside / "notes.txt").write_text("Outside fixture", encoding="utf-8")
        if os.name != "nt":
            (nested / "link.txt").symlink_to(outside / "notes.txt")
            (nested / "link-folder").symlink_to(outside, target_is_directory=True)
            (nested / "hard-link.txt").hardlink_to(outside / "notes.txt")

        def answer(request, _):
            self.assertEqual(request.working_dir.parent, self.workspace)
            self.assertEqual(request.permission_scope, PermissionScope.CHAT_ONLY)
            self.assertFalse(request.allow_paid_api_fallback)
            self.assertIn("read-only copy of the project is available in ./project/", request.prompt)
            self.assertIn("cannot change files", request.prompt)
            copy = request.working_dir / "project"
            self.assertEqual({file.name for file in (copy / "docs").iterdir()}, {"readme.md"})
            self.assertNotIn("synthetic-copy-check", (copy / "docs" / "readme.md").read_text(encoding="utf-8"))
            current = copy / "notes.txt"
            revision = current.read_text(encoding="utf-8") if current.exists() else "Removed"
            return FakeScriptStep(stdout=revision)

        self.enterContext(patch.object(self.scoped, "_dynamic_handler", answer))
        self.assertEqual(self.send("What is in notes?", "first")["messages"][-1]["text"], "First fixture")
        first_dir = self.scoped.calls[-1].working_dir
        self.assertFalse(first_dir.exists())
        private = self.engine.store.get_project_by_path(self.workspace)
        self.assertEqual(private.allowed_providers, [self.scoped.name])
        self.assertEqual(private.quota_reserves, {self.scoped.name: 12})
        self.assertEqual(self.engine.store.list_tasks(project_id=self.project.project_id), [])

        (self.project_dir / "notes.txt").unlink()
        self.assertEqual(self.send("Check again", "second")["messages"][-1]["text"], "Removed")
        self.assertNotEqual(self.scoped.calls[-1].working_dir, first_dir)
        self.assertFalse(self.scoped.calls[-1].working_dir.exists())
        self.assertIn("What is in notes?", self.scoped.calls[-1].prompt)
        self.assertEqual(self.free.calls, [])

        free_chat = self.service.create_chat()
        with patch("oksoko.conversation.WorkFolders.snapshot_project") as snapshot_project:
            self.service.send(free_chat["id"], "Free question", "free")
        snapshot_project.assert_not_called()
        self.assertFalse((self.free.calls[-1].working_dir / "project").exists())
        self.assertNotIn("./project/", self.free.calls[-1].prompt)

    def test_snapshot_failure_answers_and_removes_previous_context(self):
        (self.project_dir / "notes.txt").write_text("Before failure", encoding="utf-8")
        self.scoped.enqueue(FakeScriptStep(stdout="First answer"))
        self.send("Check the file", "first")
        self.assertFalse(self.scoped.calls[-1].working_dir.exists())
        (self.project_dir / "notes.txt").unlink()
        self.project_dir.rmdir()
        self.scoped.enqueue(FakeScriptStep(stdout="Fallback answer"))
        chat = self.send("Can you continue?", "second")
        note = translate("en", "chat.project_snapshot_unavailable")
        self.assertEqual(chat["messages"][-1]["text"], f"Fallback answer\n\n{note}")
        self.assertFalse(self.scoped.calls[-1].working_dir.exists())
        self.assertNotIn("./project/", self.scoped.calls[-1].prompt)
        self.assertEqual(self.send("Can you continue?", "second"), chat)
        self.assertEqual(len(self.scoped.calls), 2)

    @unittest.skipIf(os.name == "nt", "Creating symlinks can require Windows privileges")
    def test_snapshot_refuses_a_redirected_registered_folder(self):
        (self.project_dir / "notes.txt").write_text("Moved fixture", encoding="utf-8")
        moved = self.project_dir.rename(self.root / "moved-project")
        self.project_dir.symlink_to(moved, target_is_directory=True)
        self.scoped.enqueue(FakeScriptStep(stdout="Fallback answer"))
        reply = self.send("Can you read the project?", "redirected")["messages"][-1]["text"]
        self.assertIn(translate("en", "chat.project_snapshot_unavailable"), reply)
        self.assertFalse(self.scoped.calls[-1].working_dir.exists())

    def test_oversized_snapshot_reports_one_localized_note_through_panel(self):
        (self.project_dir / "notes.txt").write_text("Large for this fixture", encoding="utf-8")
        work = self.enterContext(closing(WorkService(self.service, start=False)))
        server = self.panel(work)
        self.assertEqual(panel_request(server, "POST", "/api/ui/preferences", {"lang": "tr", "mode": "simple"})[0],
                         200)
        self.scoped.enqueue(FakeScriptStep(stdout="Fallback answer"))
        with patch("oksoko.work_folders._MAX_BYTES", 1):
            status, payload = panel_request(server, "POST", f"/api/chats/{self.chat['id']}/messages", {
                "workspace_id": self.project.project_id, "text": "Continue", "request_id": "oversized",
            })
        self.assertEqual(status, 200, payload)
        note = translate("tr", "chat.project_snapshot_unavailable")
        self.assertEqual(payload["chat"]["messages"][-1]["text"], f"Fallback answer\n\n{note}")
        self.assertFalse(self.scoped.calls[-1].working_dir.exists())
        self.assertEqual(list(self.workspace.glob(".folder-*")), [])

    def test_empty_project_allowlist_cannot_fall_back_to_free_provider(self):
        self.engine.update_project_config(self.project_dir, allowed_providers=[])
        with self.assertRaises(ConversationError) as caught:
            self.send("Any answer?", "restricted")
        self.assertEqual(caught.exception.status, 503)
        self.assertEqual(self.free.calls, [])

    def test_panel_project_list_uses_the_work_folder_root(self):
        inside = self.work_root / "group" / "inside"
        inside.mkdir(parents=True)
        project = self.engine.init_project(inside)
        work = self.enterContext(closing(WorkService(self.service, start=False)))
        server = self.panel(work)
        status, payload = panel_request(server, "GET", "/api/projects")
        self.assertEqual(status, 200, payload)
        folders = {item["id"]: item["work_folder"] for item in payload["projects"]}
        self.assertEqual(folders, {project.project_id: "group/inside", self.project.project_id: None})

    def panel(self, work):
        return SimpleNamespace(host="127.0.0.1:3100", origin="http://127.0.0.1:3100", token="a" * 64,
                               conversations=self.service, work=work, jobs=SimpleNamespace(engine=self.engine),
                               onboarding=SimpleNamespace(folders=None))


panel_request = web_fixture.WebConversationsTests.history_request


class ProjectChatAssignWorkTests(unittest.TestCase):
    @unittest.skipUnless(shutil.which("node"), "node is not installed")
    def test_assign_work_defaults_to_the_scoped_project_folder(self):
        harness = panel_fixture.DOM_SCENARIO.split("for (const mode of", 1)[0].replace(
            '{projects: [{id: "workspace", name: "Fixture", path: "/fixture"}]}',
            '{projects: [{id: "workspace", name: "Fixture", work_folder: "group/fixture"},'
            ' {id: "outside", name: "Outside", work_folder: null}]}',
        )
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            shutil.copytree(panel_fixture.STATIC / "js", root / "js")
            (root / "package.json").write_text('{"type": "module"}', encoding="ascii")
            fixture = root / "project-chat.mjs"
            fixture.write_text(harness + ASSIGN_WORK_SCENARIO, encoding="utf-8")
            result = subprocess.run([shutil.which("node"), str(fixture)], capture_output=True, text=True,
                                    shell=False, timeout=15)
        self.assertEqual(result.returncode, 0, result.stderr)


ASSIGN_WORK_SCENARIO = r"""
await view.refresh({});
store.folder = "previous-selection";
for (const [scope, folder] of [["workspace", "group/fixture"], ["outside", undefined],
                               ["", "previous-selection"]]) {
  change(stage.querySelector("select"), scope);
  if (scope) {
    const composer = stage.querySelector("form");
    composer.querySelector("textarea").value = "Project question";
    composer.dispatchEvent(new Event("submit", {cancelable: true}));
    await tick();
    assert.equal(store.chatId, "scoped");
  }
  const panel = openAssignment();
  assert.ok(named(panel, folder || "Add folder"));
  panel.querySelector("textarea").value = "Inspect the files";
  panel.querySelector("form").dispatchEvent(new Event("submit", {cancelable: true}));
  await tick();
  assert.equal(post()[1], scope ? "/api/chats/scoped/work" : "/api/work");
  assert.equal(submitted.folder, folder);
  assert.equal(submitted.workspace_id, scope || undefined);
  await tick();
}
"""
