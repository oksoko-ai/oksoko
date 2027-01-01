"""Regression tests for v0.8.12 project lists and actionable error messages (B10, B11)."""

from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path

from oksoko.adapters import AgyAdapter, ClaudeAdapter, FakeAdapter, ModelOption, RunRequest
from oksoko.adapters.registry import AdapterRegistry
from oksoko.config import GlobalConfig, resolve_paths
from oksoko.conversation import ConversationError, ConversationService
from oksoko.core import OksokoEngine, PolicyViolationError
from oksoko.mcp_server import OksokoMCPServer
from oksoko.models import Mode, PermissionScope, TaskPriority, WorkspaceType
from oksoko.onboarding import OnboardingError, OnboardingService
from oksoko.panel_i18n import translate_service_text
from oksoko.runner import ProcessRunner
from oksoko.setup_wizard import SetupWizard
from oksoko.telegram_bot import registered_project_identity, registered_projects


class UserProjectListingTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.paths = resolve_paths(self.root / "oksoko")
        self.adapter = FakeAdapter("fixture")
        self.engine = OksokoEngine(
            paths=self.paths,
            registry=AdapterRegistry([self.adapter]),
            config=GlobalConfig(allowed_providers=["fixture"], provider_priority=["fixture"], max_retries=0),
        )

        # User projects: including names "plan" and "team" and user-registered general_chat.
        self.user_alpha = self.root / "alpha"
        self.user_plan = self.root / "plan"
        self.user_team = self.root / "team"
        for folder in (self.user_alpha, self.user_plan, self.user_team):
            folder.mkdir()

        self.proj_alpha = self.engine.init_project(self.user_alpha, allowed_providers=["fixture"])
        self.proj_plan = self.engine.init_project(self.user_plan, allowed_providers=["fixture"])
        self.proj_team = self.engine.init_project(
            self.user_team, allowed_providers=["fixture"], workspace_type=WorkspaceType.GENERAL_CHAT,
        )

        # Internal workspaces: shared job stages, conversation workspace, and an internal workspace
        # outside conversation_workspace_dir to prove filtering uses registration metadata, not path text.
        self.internal_plan = self.paths.conversation_workspace_dir / "work-job1" / "plan"
        self.internal_team = self.paths.conversation_workspace_dir / "work-job1" / "team"
        self.internal_chat = self.paths.conversation_workspace_dir / "chat-1"
        self.internal_custom = self.root / "internal_outside"
        for folder in (self.internal_plan, self.internal_team, self.internal_chat, self.internal_custom):
            folder.mkdir(parents=True)

        self.proj_internal_plan = self.engine.init_project(
            self.internal_plan, allowed_providers=["fixture"],
            workspace_type=WorkspaceType.GENERAL_CHAT, _internal_workspace=True,
        )
        self.proj_internal_team = self.engine.init_project(
            self.internal_team, allowed_providers=["fixture"],
            workspace_type=WorkspaceType.GENERAL_CHAT, _internal_workspace=True,
        )
        self.proj_internal_chat = self.engine.init_project(
            self.internal_chat, allowed_providers=["fixture"],
            workspace_type=WorkspaceType.GENERAL_CHAT, _internal_workspace=True,
        )
        self.proj_internal_custom = self.engine.init_project(
            self.internal_custom, allowed_providers=["fixture"],
            workspace_type=WorkspaceType.GENERAL_CHAT, _internal_workspace=True,
        )

    def test_store_preserves_internal_records_but_user_projects_excludes_them(self):
        all_ids = {p.project_id for p in self.engine.store.list_projects()}
        self.assertEqual(len(all_ids), 7)

        user_projects = self.engine.store.list_user_projects(self.paths)
        user_ids = {p.project_id for p in user_projects}
        self.assertEqual(user_ids, {self.proj_alpha.project_id, self.proj_plan.project_id, self.proj_team.project_id})
        self.assertTrue(self.proj_internal_custom.internal_workspace)
        self.assertFalse(self.proj_team.internal_workspace)

    def test_mcp_projects_lists_only_user_projects(self):
        server = OksokoMCPServer(self.engine, multi_project=True)
        payload = server._projects()
        returned_ids = {row["project_id"] for row in payload["projects"]}
        self.assertEqual(
            returned_ids,
            {self.proj_alpha.project_id, self.proj_plan.project_id, self.proj_team.project_id},
        )
        by_id = {row["project_id"]: row for row in payload["projects"]}
        self.assertEqual(by_id[self.proj_plan.project_id]["name"], "plan")
        self.assertEqual(by_id[self.proj_team.project_id]["workspace_type"], "general_chat")

    def test_onboarding_setup_and_conversation_exclude_all_internal_workspaces(self):
        onboarding = OnboardingService(self.engine, None)
        ws_ids = {item["id"] for item in onboarding._workspaces()}
        self.assertEqual(ws_ids, {self.proj_alpha.project_id, self.proj_plan.project_id, self.proj_team.project_id})

        wizard = SetupWizard(onboarding)
        wizard_ids = {proj.project_id for proj in wizard._workspaces()}
        self.assertEqual(wizard_ids, {self.proj_alpha.project_id, self.proj_plan.project_id, self.proj_team.project_id})

        conversations = ConversationService(self.engine)
        with self.assertRaises(ConversationError):
            conversations._workspace(self.proj_internal_custom.project_id)
        # User-registered general_chat project remains selectable.
        found, _ = conversations._workspace(self.proj_team.project_id)
        self.assertEqual(found.project_id, self.proj_team.project_id)

    def test_telegram_registered_projects_excludes_all_internal_workspaces(self):
        listed = registered_projects(self.paths)
        listed_paths = {item.path for item in listed}
        self.assertEqual(
            listed_paths,
            {str(self.user_alpha.resolve()), str(self.user_plan.resolve()), str(self.user_team.resolve())},
        )
        self.assertIsNone(registered_project_identity(self.paths, self.internal_plan))
        self.assertIsNone(registered_project_identity(self.paths, self.internal_custom))
        self.assertIsNotNone(registered_project_identity(self.paths, self.user_team))


class EffortMessageTests(unittest.TestCase):
    def test_claude_haiku_reports_no_effort_levels(self):
        adapter = ClaudeAdapter()
        with self.assertRaises(ValueError) as ctx:
            adapter.validate_model_selection("haiku", "low")
        msg = str(ctx.exception)
        self.assertIn("does not support the requested effort for this model", msg)
        self.assertIn("no effort levels", msg)

    def test_claude_sonnet_lists_supported_efforts(self):
        adapter = ClaudeAdapter()
        with self.assertRaises(ValueError) as ctx:
            adapter.validate_model_selection("sonnet", "xhigh")
        msg = str(ctx.exception)
        self.assertIn("does not support the requested effort for this model", msg)
        self.assertIn("supported efforts: low, medium, high", msg)

    def test_agy_lists_supported_efforts_or_none(self):
        adapter = AgyAdapter()
        with self.assertRaises(ValueError) as ctx:
            adapter.validate_model_selection("gemini-4-neon", "low", probe=False)
        msg = str(ctx.exception)
        self.assertIn("does not support the requested effort for this model", msg)
        self.assertIn("supported efforts: medium, high", msg)

        with self.assertRaises(ValueError) as ctx:
            adapter.validate_model_selection("gpt-5.4", "high", probe=False)
        msg_none = str(ctx.exception)
        self.assertIn("does not support the requested effort for this model", msg_none)
        self.assertIn("no effort levels", msg_none)

    def test_agy_live_catalog_lists_supported_efforts(self):
        adapter = AgyAdapter()
        live = (
            ModelOption("gemini-4-neon-medium"),
            ModelOption("gemini-4-neon-high"),
            ModelOption("gpt-5.4"),
        )
        with self.assertRaises(ValueError) as ctx:
            adapter._validate_model_catalog_selection("gemini-4-neon", "low", catalog=live)
        self.assertIn("supported efforts: medium, high", str(ctx.exception))


class IdempotencyMessageTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.project = self.root / "secret_project_dir"
        self.project.mkdir()
        self.adapter = FakeAdapter("fixture")
        self.engine = OksokoEngine(
            paths=resolve_paths(self.root / "oksoko"),
            registry=AdapterRegistry([self.adapter]),
            config=GlobalConfig(allowed_providers=["fixture"], provider_priority=["fixture"], max_retries=0),
        )
        self.engine.init_project(self.project, allowed_providers=["fixture"])
        self.secret_prompt = "Audit the SECRET_ALPHA_PROMPT module"
        self.engine.run_managed_task(
            project_path=self.project,
            prompt=self.secret_prompt,
            mode=Mode.SOLO,
            permission_scope=PermissionScope.READ_ONLY,
            idempotency_key="idem-b11-key",
            timeout_seconds=120,
        )

    def test_policy_mismatch_names_differing_fields_only(self):
        with self.assertRaises(PolicyViolationError) as ctx:
            self.engine.run_managed_task(
                project_path=self.project,
                prompt=self.secret_prompt,
                mode=Mode.SOLO,
                permission_scope=PermissionScope.READ_ONLY,
                idempotency_key="idem-b11-key",
                timeout_seconds=300,
            )
        msg = str(ctx.exception)
        self.assertIn("Idempotency key is already bound to a different task policy", msg)
        self.assertIn("timeout_seconds", msg)
        self.assertNotIn("300", msg)
        self.assertNotIn("120", msg)
        self.assertNotIn("SECRET_ALPHA_PROMPT", msg)
        self.assertNotIn("secret_project_dir", msg)

    def test_policy_mismatch_lists_multiple_differing_fields(self):
        with self.assertRaises(PolicyViolationError) as ctx:
            self.engine.run_managed_task(
                project_path=self.project,
                prompt=self.secret_prompt,
                mode=Mode.SOLO,
                permission_scope=PermissionScope.WORKSPACE_WRITE,
                priority=TaskPriority.CRITICAL,
                idempotency_key="idem-b11-key",
                timeout_seconds=240,
            )
        msg = str(ctx.exception)
        self.assertIn("permission_scope", msg)
        self.assertIn("priority", msg)
        self.assertIn("timeout_seconds", msg)
        self.assertNotIn("working_dir", msg)
        self.assertNotIn("240", msg)

    def test_request_role_mismatch_names_differing_fields_without_prompt(self):
        with self.assertRaises(PolicyViolationError) as ctx:
            self.engine.run_managed_task(
                project_path=self.project,
                prompt="A completely different SECRET_BETA_PROMPT",
                mode=Mode.SOLO,
                permission_scope=PermissionScope.READ_ONLY,
                idempotency_key="idem-b11-key",
                timeout_seconds=120,
            )
        msg = str(ctx.exception)
        self.assertIn("already bound to a different request/role", msg)
        self.assertIn("prompt", msg)
        self.assertNotIn("SECRET_BETA_PROMPT", msg)
        self.assertNotIn("SECRET_ALPHA_PROMPT", msg)


class PrivateLogTests(unittest.TestCase):
    def test_omitted_output_names_a_reason_and_the_next_step(self):
        logs = Path(self.enterContext(tempfile.TemporaryDirectory()))
        result = ProcessRunner(logs).run(
            [sys.executable, "-c", "print('PRIVATE-ANSWER')"], cwd=logs, timeout_seconds=30,
            log_name="fixture", on_start=lambda *_: None,
        )
        text = Path(result.log_path).read_text()
        self.assertIn("=== STDOUT ===\n[omitted]\n", text)
        self.assertIn("output_omitted=private_agent_output", text)
        self.assertIn("oksoko task-status TASK_ID --receipt", text)
        self.assertNotIn("PRIVATE-ANSWER", text)
        self.assertNotIn(str(logs), text)


class MessageI18nTests(unittest.TestCase):
    def test_effort_and_idempotency_messages_translate_to_turkish_and_english(self):
        cases = (
            (
                "Adapter 'claude' does not support the requested effort for this model "
                "(supported efforts: low, medium, high)",
                "low, medium, high",
            ),
            (
                "Adapter 'claude' does not support the requested effort for this model "
                "(this model supports no effort levels)",
                "'claude'",
            ),
            (
                "Idempotency key is already bound to a different task policy "
                "(differing fields: timeout_seconds, priority)",
                "timeout_seconds, priority",
            ),
        )
        for english, token in cases:
            tr_text = translate_service_text("tr", english)
            en_text = translate_service_text("en", english)
            self.assertNotEqual(tr_text, english)
            self.assertIn(token, tr_text)
            self.assertEqual(en_text, english)


if __name__ == "__main__":
    unittest.main()
