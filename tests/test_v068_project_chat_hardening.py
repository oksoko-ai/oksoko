"""Offline regression coverage for scoped conversation dispatch and snapshot lifetime."""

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
from oksoko.models import Mode, PermissionScope, RoutingPolicy
from oksoko.panel_i18n import translate
from oksoko.platform import get_platform
from oksoko.store import LeaseConflictError
from oksoko.work import WorkService
from oksoko.work_folders import WorkFolders


class ProjectChatHardeningTests(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        folders = root / "folders"
        self.source = folders / "source"
        self.other = folders / "other"
        self.source.mkdir(parents=True)
        self.other.mkdir()
        self.enterContext(patch.dict(os.environ, {"OKSOKO_WEB_PROJECT_ROOT": str(folders)}))
        self.allowed = FakeAdapter("scoped")
        self.hosted = FakeAdapter("global")
        self.engine = OksokoEngine(
            paths=resolve_paths(root / "state"), registry=AdapterRegistry([self.allowed, self.hosted]),
            config=GlobalConfig(allowed_providers=[self.hosted.name], max_retries=0, auto_failover=True),
        )
        self.project = self.engine.init_project(self.source, allowed_providers=[self.allowed.name])
        self.other_project = self.engine.init_project(self.other, allowed_providers=[self.hosted.name])
        self.service = ConversationService(self.engine)
        self.work = self.enterContext(closing(WorkService(self.service, start=False)))
        self.server = SimpleNamespace(host="127.0.0.1:3100", origin="http://127.0.0.1:3100", token="f" * 64,
                                      conversations=self.service, work=self.work)
        self.scope = {"workspace_id": self.project.project_id}
        self.chat = self.service.create_chat(**self.scope)
        self.workspace = self.engine.paths.conversation_workspace_dir / self.chat["id"]
        (self.source / "notes.txt").write_text("Fixture project text", encoding="utf-8")

    def request(self, method, path, body=None):
        return web_fixture.WebConversationsTests.history_request(self.server, method, path, body)

    def send(self, request_id="chat"):
        return self.service.send(self.chat["id"], "Discuss the project", request_id, **self.scope)

    def submit(self, **fields):
        return self.work.submit(self.chat["id"], {
            **self.scope, "mode": "shadow", "text": "Review the earlier discussion", "request_id": "work", **fields,
        })

    def test_folderless_work_retains_the_chat_policy_and_history(self):
        self.allowed.enqueue(FakeScriptStep(stdout="Evidence from the source project"))
        self.send()
        job = self.submit()
        # Claim through a fresh service to exercise the persisted binding.
        with closing(WorkService(self.service, start=False)) as reopened:
            claimed = reopened._claim()
            self.assertEqual(claimed["chat_workspace_id"], self.project.project_id)
            self.assertIsNone(claimed["folder"])
            reopened._run(claimed)
        self.assertEqual(self.work.get(job["id"])["status"], "succeeded")
        self.assertIn("Evidence from the source project", self.allowed.calls[-1].prompt)
        self.assertEqual(self.hosted.calls, [])

    def test_work_rejects_foreign_folders_and_revalidates_between_stages(self):
        with self.assertRaises(ConversationError) as rejected:
            self.submit(folder="other")
        self.assertEqual(str(rejected.exception), translate("en", "error.work_chat_folder"))
        nested = self.source / "separate-project"
        nested.mkdir()
        self.engine.init_project(nested, allowed_providers=[self.hosted.name])
        for folder in ("source/separate-project", "source"):
            with self.subTest(folder=folder), self.assertRaises(ConversationError):
                self.submit(folder=folder)
        job = self.submit(mode="analysis")
        save = self.work.save_stage

        def revoke_after_plan(job_id, name, result):
            save(job_id, name, result)
            if name == "plan":
                self.engine.update_project_config(self.source, allowed_providers=[self.hosted.name])

        with patch.object(self.work, "save_stage", side_effect=revoke_after_plan):
            self.work._run(self.work._claim())
        self.assertEqual(self.work.get(job["id"])["status"], "failed")
        self.assertEqual(len(self.allowed.calls), 1)
        self.assertEqual(self.hosted.calls, [])

    def test_local_only_status_and_dispatch_exclude_the_hosted_provider(self):
        project = self.engine.update_project_config(self.source, routing_policy=RoutingPolicy.LOCAL_ONLY)
        self.assertEqual(self.service.status(project=project), {"status": "setup_required", "providers": []})
        with self.assertRaises(ConversationError):
            self.send()
        self.assertEqual(self.allowed.calls, [])

    def test_chat_failover_follows_source_setting(self):
        self.engine.update_project_config(
            self.source, allowed_providers=[self.allowed.name, self.hosted.name], auto_failover=False,
        )
        for adapter in (self.allowed, self.hosted):
            adapter.enqueue(FakeScriptStep(returncode=1, stderr="rate limit exceeded"))
        with self.assertRaises(ConversationError):
            self.send()
        private = self.engine.store.get_project_by_path(self.workspace)
        self.assertFalse(private.auto_failover)
        self.assertEqual(len(self.allowed.calls + self.hosted.calls), 1)

    def test_source_policy_revoked_after_snapshot_denies_fenced_launch(self):
        authorize = self.engine.store.authorize_attempt_launch

        def revoke(*args, **kwargs):
            turn = self.allowed.calls[-1].working_dir
            self.assertTrue((turn / "project" / "notes.txt").is_file())
            self.engine.update_project_config(self.source, routing_policy=RoutingPolicy.LOCAL_ONLY)
            return authorize(*args, **kwargs)

        with patch.object(self.engine.store, "authorize_attempt_launch", side_effect=revoke) as gate:
            with self.assertRaises(ConversationError):
                self.send()
        gate.assert_called_once()
        private = self.engine.store.get_project_by_path(self.workspace)
        task, = self.engine.store.list_tasks(project_id=private.project_id)
        attempt, = self.engine.store.list_attempts(task.task_id)
        self.assertFalse(attempt["launch_authorized"])
        self.assertFalse(self.allowed.calls[-1].working_dir.exists())

    def test_team_worker_launch_rechecks_the_chat_projects_policy(self):
        job = self.submit(mode="analysis")

        def revoke_on_worker(request, _):
            if request.working_dir.name == "plan":
                return FakeScriptStep(stdout='{"steps":["Inspect context","Identify risks"]}')
            if ":sub:" in (request.idempotency_key or ""):
                self.engine.update_project_config(self.source, routing_policy=RoutingPolicy.LOCAL_ONLY)
            return FakeScriptStep(stdout="Fixture response")

        with patch.object(self.allowed, "_dynamic_handler", revoke_on_worker):
            self.work._run(self.work._claim())
        team = self.engine.store.get_project_by_path(
            self.engine.paths.conversation_workspace_dir / ("work-" + job["id"]) / "team",
        )
        attempts = [attempt for task in self.engine.store.list_tasks(project_id=team.project_id)
                    if task.parent_task_id is not None
                    for attempt in self.engine.store.list_attempts(task.task_id)]
        self.assertTrue(attempts)
        self.assertFalse(any(attempt["launch_authorized"] for attempt in attempts))

    def test_first_work_request_creates_scoped_chat_and_is_idempotent(self):
        request = {**self.scope, "mode": "shadow", "text": "Review the discussion", "request_id": "first-action"}
        status, payload = self.request("POST", "/api/work", request)
        self.assertEqual(status, 202, payload)
        path = "/api/chats/" + payload["job"]["chat_id"]
        query = f"?workspace_id={self.project.project_id}"
        status, chat = self.request("GET", path + query)
        self.assertEqual(status, 200)
        self.assertEqual(chat["chat"]["workspace_id"], self.project.project_id)
        self.assertEqual(self.request("GET", path)[0], 404)
        self.assertEqual(self.request("POST", "/api/work", request), (202, payload))
        self.assertEqual(self.request("POST", path + "/messages", {
            **self.scope, "text": "Continue in this chat", "request_id": "continue",
        })[0], 200)
        self.assertEqual(self.request("POST", "/api/work", {**request, "workspace_id": None})[0], 400)
        self.assertEqual(self.request("POST", "/api/work", {**request, "workspace_id": "unknown"})[0], 404)
        with self.service._database() as connection:
            connection.execute(
                """CREATE TRIGGER reject_job BEFORE INSERT ON panel_work
                   BEGIN SELECT RAISE(ABORT, 'fixture insert failure'); END""",
            )
        chats = self.service.list_chats(**self.scope)
        self.assertEqual(self.request("POST", "/api/work", {**request, "request_id": "rejected"})[0], 500)
        self.assertEqual(self.service.list_chats(**self.scope), chats)

    def test_existing_work_migrates_scope_from_its_chat(self):
        job = self.submit()
        with self.service._database() as connection:
            connection.execute("ALTER TABLE panel_work DROP COLUMN chat_workspace_id")
        with closing(WorkService(self.service, start=False)) as reopened:
            claimed = reopened._claim()
        self.assertEqual(claimed["id"], job["id"])
        self.assertEqual(claimed["chat_workspace_id"], self.project.project_id)
        self.assertIsNone(claimed["owner_project_id"])

    def test_snapshot_holds_shared_read_lease_only_during_copy(self):
        snapshot = WorkFolders.snapshot_project
        store = self.engine.store

        def copying(folders, *args):
            with self.assertRaises(LeaseConflictError):
                store.create_director_session(self.project.project_id, "writer", Mode.SOLO,
                                              permission_scope=PermissionScope.WORKSPACE_WRITE)
            return snapshot(folders, *args)

        def reply(request, _):
            self.assertFalse(store.get_lease(self.project.project_id).active)
            self.assertTrue((request.working_dir / "project" / "notes.txt").is_file())
            return FakeScriptStep(stdout="Snapshot ready")

        with patch.object(WorkFolders, "snapshot_project", copying), patch.object(self.allowed, "_dynamic_handler", reply):
            self.assertEqual(self.send()["messages"][-1]["text"], "Snapshot ready")
        self.assertFalse(self.allowed.calls[-1].working_dir.exists())
        writer = store.create_director_session(
            self.project.project_id, "writer", Mode.SOLO, permission_scope=PermissionScope.WORKSPACE_WRITE,
        )
        try:
            with patch.object(WorkFolders, "snapshot_project") as copy:
                text = self.send("busy")["messages"][-1]["text"]
            copy.assert_not_called()
            self.assertIn(translate("en", "chat.project_snapshot_unavailable"), text)
        finally:
            store.release_session(writer.session_id)

    def test_recovery_and_erasure_remove_abandoned_and_legacy_copies(self):
        self.send()
        abandoned = self.workspace / ("turn-" + "1" * 64) / "project"
        abandoned.mkdir(parents=True)
        private = self.engine.store.get_project_by_path(self.workspace)
        session = self.engine.store.acquire_shared_read_session(private.project_id, "fixture", Mode.CHAT)
        try:
            self.service.recover_snapshots()
            self.assertTrue(abandoned.exists())
            with self.assertRaises(ConversationError):
                self.service.clear_memory(self.project.project_id, self.chat["id"])
        finally:
            self.engine.store.release_session(session.session_id)
        self.engine.store.acquire_shared_read_session(private.project_id, "fixture", Mode.CHAT, pid=2**31 - 1)
        self.service.recover_snapshots()
        self.assertFalse(abandoned.parent.exists())
        self.assertFalse(self.engine.store.get_lease(private.project_id).active)
        legacy = self.workspace / "project"
        legacy.mkdir()
        (legacy / "old.txt").write_text("Old snapshot", encoding="utf-8")
        with self.service._inference_slot():
            with self.assertRaises(ConversationError):
                self.service.clear_memory(self.project.project_id, self.chat["id"])
        self.assertTrue(legacy.exists())
        self.service.clear_memory(self.project.project_id, self.chat["id"])
        self.assertFalse(legacy.exists())
        self.assertEqual(self.service.get_chat(self.chat["id"], **self.scope)["messages"], [])

    def test_snapshot_excludes_provider_paths_before_opening_files(self):
        names = ("OpenCode.JSON", "opencode.jsonc", "auth.json", "oauth_creds.json", "token.json",
                 "system-defaults.json", "mcp_config.json",
                 "settings.json", ".codex/config.toml", "credentials/session.json", "custom-provider.yaml")
        nested = self.source / "docs"
        for name in names:
            path = nested / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text("Synthetic configuration fixture", encoding="utf-8")
        (nested / "readme.md").write_text("Useful text", encoding="utf-8")

        def reply(request, _):
            copied = request.working_dir / "project" / "docs"
            self.assertEqual([file.name for file in copied.iterdir()], ["readme.md"])
            return FakeScriptStep(stdout="Filtered")

        platform_class = type(get_platform())
        open_nofollow = platform_class.open_nofollow
        excluded_names = {Path(name).name.casefold() for name in names}

        def check_open(platform, path, *args, **kwargs):
            self.assertNotIn(Path(path).name.casefold(), excluded_names)
            return open_nofollow(platform, path, *args, **kwargs)

        with (
            patch.dict(os.environ, {"OPENCODE_CONFIG": str(nested / "custom-provider.yaml")}),
            patch.object(platform_class, "open_nofollow", check_open),
            patch.object(self.allowed, "_dynamic_handler", reply),
        ):
            self.assertEqual(self.send()["messages"][-1]["text"], "Filtered")


class ProjectChatFirstActionPanelTests(unittest.TestCase):
    @unittest.skipUnless(shutil.which("node"), "node is not installed")
    def test_assign_work_without_an_existing_chat_sends_the_selected_workspace(self):
        harness = panel_fixture.DOM_SCENARIO.split("for (const mode of", 1)[0].replace(
            'path: "/fixture"', 'work_folder: "fixture"',
        )
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            shutil.copytree(panel_fixture.STATIC / "js", root / "js")
            (root / "package.json").write_text('{"type": "module"}', encoding="ascii")
            fixture = root / "assign-first.mjs"
            fixture.write_text(harness + r"""
await view.refresh({});
change(stage.querySelector("select"), "workspace");
assert.equal(store.chatId, null);
const panel = openAssignment();
panel.querySelector("textarea").value = "Review the project";
panel.querySelector("form").dispatchEvent(new Event("submit", {cancelable: true}));
await tick();
assert.equal(post()[1], "/api/work");
assert.equal(submitted.workspace_id, "workspace");
assert.equal(submitted.folder, "fixture");
assert.equal(store.chatWorkspace, "workspace");
""", encoding="utf-8")
            result = subprocess.run([shutil.which("node"), str(fixture)], capture_output=True, text=True,
                                    shell=False, timeout=15)
        self.assertEqual(result.returncode, 0, result.stderr)
