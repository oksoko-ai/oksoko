"""Regression tests for v0.8.12 access scope truthfulness and strict --read-limit project."""

from __future__ import annotations

import io
import json
import os
import sqlite3
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock

from oksoko import cli, workflow_cli
from oksoko.adapters.agy import AgyAdapter
from oksoko.adapters.claude import ClaudeAdapter
from oksoko.adapters.codex import CodexAdapter
from oksoko.adapters.deepseek import DeepSeekAdapter
from oksoko.adapters.fake import FakeAdapter, FakeScriptStep
from oksoko.adapters.gemini_api import GeminiAPIAdapter
from oksoko.adapters.grok import GrokAdapter
from oksoko.adapters.kimi import KimiCodeAdapter
from oksoko.adapters.openai_compat import OpenAICompatLocalAdapter
from oksoko.adapters.opencode import OpenCodeAdapter
from oksoko.adapters.openrouter import OpenRouterAdapter
from oksoko.adapters.registry import AdapterRegistry
from oksoko.config import GlobalConfig, OksokoPaths, save_global_config
from oksoko.conversation import ConversationError, ConversationService
from oksoko.core import OksokoEngine, PolicyViolationError, SubtaskSpec, describe_launch_access
from oksoko.mcp_server import OksokoMCPServer, TOOLS_SPEC
from oksoko.models import Mode, PermissionScope, ReadLimit, TaskStatus
from oksoko.panel_i18n import translate
from oksoko.telegram_bot import msg as telegram_msg
from oksoko.work import WorkService

ROOT = Path(__file__).resolve().parent.parent
READONLY_SUMMARY_EN = "Read-only: this agent cannot change files, but it can read other files your account can read."


def _make_paths(tmp: Path) -> OksokoPaths:
    return OksokoPaths(
        config_dir=tmp / "config",
        data_dir=tmp / "data",
        state_dir=tmp / "state",
    )


def _make_engine(tmp: Path, *, os_readonly_sandbox: bool = False) -> tuple[OksokoEngine, Path, FakeAdapter, FakeAdapter]:
    paths = _make_paths(tmp)
    for d in (paths.config_dir, paths.data_dir, paths.state_dir):
        d.mkdir(parents=True, exist_ok=True, mode=0o700)
    cfg = GlobalConfig(os_readonly_sandbox=os_readonly_sandbox)
    save_global_config(paths, cfg)
    project_dir = tmp / "project-b"
    project_dir.mkdir(parents=True, exist_ok=True)
    (project_dir / "README.md").write_text("Project B\n", encoding="utf-8")

    reg = AdapterRegistry()
    codex = FakeAdapter("codex", script=[FakeScriptStep(stdout="ok-codex") for _ in range(5)])
    claude = FakeAdapter("claude", script=[FakeScriptStep(stdout="ok-claude") for _ in range(5)])
    reg.register(codex)
    reg.register(claude)
    eng = OksokoEngine(paths=paths, registry=reg)
    eng.init_project(project_dir, allowed_providers=["codex", "claude"])
    return eng, project_dir, codex, claude


class TestDescribeLaunchAccess(unittest.TestCase):
    def test_local_cli_adapters_report_account_read_and_honest_write_enforcement(self) -> None:
        codex_linux = describe_launch_access(
            PermissionScope.READ_ONLY, adapter=CodexAdapter(), platform_name="linux", os_readonly_sandbox=False,
        )
        self.assertEqual(codex_linux["write"], "none")
        self.assertEqual(codex_linux["write_enforced_by"], "provider_sandbox")
        self.assertEqual(codex_linux["read"], "account")
        self.assertFalse(codex_linux["read_enforced"])
        self.assertEqual(codex_linux["readonly_sandbox_capability"], "supported")
        self.assertEqual(codex_linux["summary"], READONLY_SUMMARY_EN)

        codex_macos = describe_launch_access(
            PermissionScope.READ_ONLY, adapter=CodexAdapter(), platform_name="darwin", os_readonly_sandbox=False,
        )
        self.assertEqual(codex_macos["write_verification"], "not verified")
        self.assertEqual(codex_macos["read"], "account")
        self.assertFalse(codex_macos["read_enforced"])

        claude_ro = describe_launch_access(
            PermissionScope.READ_ONLY, adapter=ClaudeAdapter(), platform_name="linux", os_readonly_sandbox=False,
        )
        self.assertEqual(claude_ro["write"], "none")
        self.assertEqual(claude_ro["write_enforced_by"], "provider_client")
        self.assertEqual(claude_ro["readonly_sandbox_capability"], "partial")
        self.assertEqual(claude_ro["read"], "account")
        self.assertFalse(claude_ro["read_enforced"])

        # Even with os_readonly_sandbox=True on Linux, bwrap binds / read-only so reading is still account-wide.
        claude_bwrap = describe_launch_access(
            PermissionScope.READ_ONLY, adapter=ClaudeAdapter(), platform_name="linux", os_readonly_sandbox=True,
        )
        self.assertEqual(claude_bwrap["write"], "none")
        self.assertEqual(claude_bwrap["write_enforced_by"], "os_sandbox")
        self.assertEqual(claude_bwrap["write_verification"], "verified")
        self.assertEqual(claude_bwrap["read"], "account")
        self.assertFalse(claude_bwrap["read_enforced"])

        # Antigravity without os_readonly_sandbox has unsupported readonly_sandbox.
        agy_no_sb = describe_launch_access(
            PermissionScope.READ_ONLY, adapter=AgyAdapter(), platform_name="linux", os_readonly_sandbox=False,
        )
        self.assertEqual(agy_no_sb["write_enforced_by"], "none")
        self.assertEqual(agy_no_sb["readonly_sandbox_capability"], "unsupported")
        self.assertEqual(agy_no_sb["write_verification"], "not verified")
        self.assertFalse(agy_no_sb["read_enforced"])

        # Explicit-only local CLIs without verified write isolation must say "not verified".
        for adapter in (GrokAdapter(), KimiCodeAdapter(), OpenCodeAdapter()):
            info = describe_launch_access(
                PermissionScope.READ_ONLY, adapter=adapter, platform_name="linux", os_readonly_sandbox=False,
            )
            self.assertEqual(info["read"], "account", adapter.name)
            self.assertFalse(info["read_enforced"], adapter.name)
            self.assertEqual(info["write_verification"], "not verified", adapter.name)

    def test_workspace_write_reports_isolated_copy_or_project_directory(self) -> None:
        isolated = describe_launch_access(
            PermissionScope.WORKSPACE_WRITE, adapter=ClaudeAdapter(), platform_name="linux", isolated_copy=True,
        )
        self.assertEqual(isolated["write"], "isolated_copy")
        self.assertEqual(isolated["read"], "account")
        self.assertFalse(isolated["read_enforced"])

        direct = describe_launch_access(
            PermissionScope.WORKSPACE_WRITE, adapter=ClaudeAdapter(), platform_name="linux", isolated_copy=False,
        )
        self.assertEqual(direct["write"], "project_directory")
        self.assertEqual(direct["read"], "account")
        self.assertFalse(direct["read_enforced"])

    def test_api_providers_without_file_tools_only_receive_what_oksoko_sends(self) -> None:
        for adapter in (
            OpenRouterAdapter(), DeepSeekAdapter(), GeminiAPIAdapter(),
            OpenAICompatLocalAdapter("local-openai", base_url="http://127.0.0.1:11434/v1", model="llama3"),
        ):
            info = describe_launch_access(
                PermissionScope.READ_ONLY, adapter=adapter, platform_name="linux", os_readonly_sandbox=False,
            )
            self.assertEqual(info["write"], "none", adapter.name)
            self.assertEqual(info["read"], "sent_by_oksoko", adapter.name)
            self.assertTrue(info["read_enforced"], adapter.name)
            self.assertIn("only receives what Oksoko sends", info["summary"], adapter.name)


class TestStrictReadLimitEnforcement(unittest.TestCase):
    def test_run_managed_task_refuses_read_limit_project_before_launch(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            eng, project_dir, codex, claude = _make_engine(Path(td))
            with self.assertRaises(PolicyViolationError) as ctx:
                eng.run_managed_task(
                    project_path=project_dir,
                    prompt="Inspect README.md",
                    director_provider="codex",
                    permission_scope=PermissionScope.READ_ONLY,
                    read_limit=ReadLimit.PROJECT,
                )
            err = str(ctx.exception).lower()
            self.assertIn("read", err)
            self.assertIn("account", err)
            self.assertEqual(len(codex.calls), 0)
            self.assertEqual(len(claude.calls), 0)
            project = eng.require_project(project_dir)
            self.assertIsNone(eng.store.get_lease(project.project_id))
            self.assertEqual(eng.store.list_tasks(project_id=project.project_id), [])

    def test_prompt_asking_to_stay_in_folder_is_not_strict_read_limit(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            eng, project_dir, codex, _ = _make_engine(Path(td))
            outcome = eng.run_managed_task(
                project_path=project_dir,
                prompt="Stay inside this folder only and summarize README.md",
                director_provider="codex",
                permission_scope=PermissionScope.READ_ONLY,
            )
            self.assertEqual(outcome.task.status, TaskStatus.SUCCEEDED)
            self.assertEqual(len(codex.calls), 1)
            self.assertIsNotNone(outcome.access_scope)
            self.assertEqual(outcome.access_scope["read"], "account")
            self.assertFalse(outcome.access_scope["read_enforced"])

    def test_idempotency_key_distinguishes_with_and_without_read_limit(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            eng, project_dir, codex, _ = _make_engine(Path(td))
            first = eng.run_managed_task(
                project_path=project_dir,
                prompt="Inspect README.md",
                director_provider="codex",
                permission_scope=PermissionScope.READ_ONLY,
                idempotency_key="idem-scope-1",
            )
            self.assertEqual(first.task.status, TaskStatus.SUCCEEDED)
            # Replaying without read_limit succeeds as cached replay (old records stay valid).
            replay = eng.run_managed_task(
                project_path=project_dir,
                prompt="Inspect README.md",
                director_provider="codex",
                permission_scope=PermissionScope.READ_ONLY,
                idempotency_key="idem-scope-1",
            )
            self.assertEqual(replay.task.task_id, first.task.task_id)
            self.assertEqual(len(codex.calls), 1)
            # Same key WITH read_limit="project" is a different request and must not reuse the cached run.
            with self.assertRaises(PolicyViolationError) as ctx:
                eng.run_managed_task(
                    project_path=project_dir,
                    prompt="Inspect README.md",
                    director_provider="codex",
                    permission_scope=PermissionScope.READ_ONLY,
                    idempotency_key="idem-scope-1",
                    read_limit="project",
                )
            self.assertIn("read_limit", str(ctx.exception))
            self.assertEqual(len(codex.calls), 1)

    def test_worker_delegation_refuses_read_limit_project(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            eng, project_dir, codex, claude = _make_engine(Path(td))
            project = eng.require_project(project_dir)
            session = eng.store.create_director_session(
                project.project_id, "codex", Mode.TEAM, permission_scope=PermissionScope.READ_ONLY,
            )
            with self.assertRaises(PolicyViolationError):
                eng.delegate_subtask(
                    project_path=project_dir,
                    parent_session_id=session.session_id,
                    parent_fencing_token=session.fencing_token,
                    parent_task_id=None,
                    spec=SubtaskSpec(
                        "Inspect README.md",
                        provider="claude",
                        permission_scope=PermissionScope.READ_ONLY,
                        read_limit=ReadLimit.PROJECT,
                    ),
                )
            self.assertEqual(len(codex.calls), 0)
            self.assertEqual(len(claude.calls), 0)

    def test_work_submit_refuses_read_limit_project_and_distinguishes_request_identity(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            eng, project_dir, codex, claude = _make_engine(root)
            with mock.patch.dict(os.environ, {"OKSOKO_WEB_PROJECT_ROOT": str(root)}):
                service = WorkService(ConversationService(eng), start=False)
                try:
                    folder = service.folder_for_project(project_dir)
                    with self.assertRaises(ConversationError) as ctx:
                        service.submit(
                            None,
                            {
                                "text": "Review README.md",
                                "mode": "auto",
                                "request_id": "req-strict-1",
                                "folder": folder,
                                "read_limit": "project",
                            },
                        )
                    self.assertEqual(ctx.exception.status, 409)
                    self.assertIn("account", str(ctx.exception).lower())
                    self.assertEqual(service.list(), [])
                    self.assertEqual(len(codex.calls), 0)
                    self.assertEqual(len(claude.calls), 0)

                    # Normal submit succeeds and returns access_scope.
                    job = service.submit(
                        None,
                        {
                            "text": "Review README.md",
                            "mode": "auto",
                            "request_id": "req-norm-1",
                            "folder": folder,
                        },
                    )
                    presented = service.present(job)
                    self.assertIn("access_scope", presented)
                    self.assertEqual(presented["access_scope"]["summary"], READONLY_SUMMARY_EN)

                    # Same request_id with read_limit="project" is a different request (409 conflict).
                    with self.assertRaises(ConversationError) as ctx2:
                        service.submit(
                            None,
                            {
                                "text": "Review README.md",
                                "mode": "auto",
                                "request_id": "req-norm-1",
                                "folder": folder,
                                "read_limit": "project",
                            },
                        )
                    self.assertEqual(ctx2.exception.status, 409)
                finally:
                    service.close()

    def test_persisted_read_limit_holds_across_resume_rerun_and_work_execution(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            eng, project_dir, codex, claude = _make_engine(root)
            # Run one normal task, then persist read_limit="project" and paused_quota on its DB record.
            seed = eng.run_managed_task(
                project_path=project_dir,
                prompt="Inspect README.md",
                director_provider="codex",
                permission_scope=PermissionScope.READ_ONLY,
                idempotency_key="persisted-rl-1",
            )
            task = seed.task
            before_calls = len(codex.calls)
            spec = dict(task.execution_spec or {})
            spec["read_limit"] = "project"
            with sqlite3.connect(eng.paths.db_file) as conn:
                conn.execute(
                    "UPDATE tasks SET status = ?, execution_spec_json = ? WHERE task_id = ?",
                    (TaskStatus.PAUSED_QUOTA.value, json.dumps(spec), task.task_id),
                )
                conn.commit()

            # resume_project must not launch any local CLI agent for a task with read_limit="project".
            outcomes = eng.resume_project(project_dir, force=True)
            self.assertEqual(outcomes, [])
            self.assertEqual(len(codex.calls), before_calls)
            self.assertEqual(len(claude.calls), 0)

            # rerun_task must preserve read_limit="project" and refuse on confirm before launch.
            with self.assertRaises(PolicyViolationError) as ctx:
                eng.rerun_task(
                    task.task_id, project_path=project_dir, confirm=True, ack_replay_risk=("non_idempotent",),
                )
            self.assertIn("read-limit", str(ctx.exception).lower())
            self.assertEqual(len(codex.calls), before_calls)

            # WorkExecution.run() must also refuse a persisted panel_work row with read_limit="project".
            from oksoko.work_execution import WorkExecution, WorkFailed

            with mock.patch.dict(os.environ, {"OKSOKO_WEB_PROJECT_ROOT": str(root)}):
                service = WorkService(ConversationService(eng), start=False)
                try:
                    folder = service.folder_for_project(project_dir)
                    job = service.submit(
                        None,
                        {"text": "Review README.md", "mode": "auto", "request_id": "req-exec-rl", "folder": folder},
                    )
                    with service.conversations._database() as conn:
                        conn.execute("UPDATE panel_work SET read_limit = 'project' WHERE id = ?", (job["id"],))
                        row = conn.execute("SELECT * FROM panel_work WHERE id = ?", (job["id"],)).fetchone()
                    execution = WorkExecution(service, dict(row))
                    with self.assertRaises(WorkFailed) as wctx:
                        execution.run()
                    self.assertEqual(wctx.exception.status, "blocked")
                    self.assertEqual(len(codex.calls), before_calls)
                    self.assertEqual(len(claude.calls), 0)
                finally:
                    service.close()

    def test_workflow_cli_arena_and_warm_codex_refuse_read_limit_project(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            eng, project_dir, codex, claude = _make_engine(Path(td))
            rc = cli.main(
                [
                    "--project", str(project_dir), "arena",
                    "--candidate", "codex", "--baseline", "claude",
                    "--require", "ok", "--read-limit", "project", "--confirm", "Summarize",
                ],
                engine=eng,
            )
            self.assertNotEqual(rc, 0)
            self.assertEqual(len(codex.calls), 0)
            self.assertEqual(len(claude.calls), 0)


class TestSurfacesShowAccessScope(unittest.TestCase):
    def test_cli_route_explain_run_and_work_submit_show_access_scope(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            eng, project_dir, codex, _ = _make_engine(root)
            cfg = eng.refresh_config()
            cfg.work_folder_root = str(root)
            save_global_config(eng.paths, cfg)
            eng.refresh_config()

            # route explain --json and human output
            buf_json = io.StringIO()
            with redirect_stdout(buf_json):
                rc = cli.main(["--project", str(project_dir), "route", "explain", "--json"], engine=eng)
            self.assertEqual(rc, 0)
            route_json = json.loads(buf_json.getvalue())
            self.assertIn("access_scope", route_json)
            self.assertEqual(route_json["access_scope"]["read"], "account")
            self.assertFalse(route_json["access_scope"]["read_enforced"])

            buf_text = io.StringIO()
            with redirect_stdout(buf_text):
                rc = cli.main(["--project", str(project_dir), "route", "explain"], engine=eng)
            self.assertEqual(rc, 0)
            self.assertEqual(buf_text.getvalue().count(READONLY_SUMMARY_EN), 1)

            # run --json and human output and receipt
            buf_run_json = io.StringIO()
            with redirect_stdout(buf_run_json):
                rc = cli.main(
                    ["--project", str(project_dir), "run", "--agent", "codex", "--json", "Summarize README"],
                    engine=eng,
                )
            self.assertEqual(rc, 0)
            run_json = json.loads(buf_run_json.getvalue())
            self.assertIn("access_scope", run_json)
            self.assertEqual(run_json["access_scope"]["summary"], READONLY_SUMMARY_EN)
            self.assertIn("access_scope", run_json["receipt"][0])

            buf_run_text = io.StringIO()
            with redirect_stdout(buf_run_text):
                rc = cli.main(
                    ["--project", str(project_dir), "run", "--agent", "codex", "Summarize README again"],
                    engine=eng,
                )
            self.assertEqual(rc, 0)
            self.assertEqual(buf_run_text.getvalue().count(READONLY_SUMMARY_EN), 1)

            # run --read-limit project refuses without starting adapter
            before_calls = len(codex.calls)
            rc_refused = cli.main(
                ["--project", str(project_dir), "run", "--agent", "codex", "--read-limit", "project", "Summarize"],
                engine=eng,
            )
            self.assertNotEqual(rc_refused, 0)
            self.assertEqual(len(codex.calls), before_calls)

            # work submit --read-limit project refuses
            with mock.patch.dict(os.environ, {"OKSOKO_WEB_PROJECT_ROOT": str(root)}):
                rc_work_refused = cli.main(
                    [
                        "--project", str(project_dir), "work", "submit",
                        "--mode", "auto", "--read-limit", "project", "Review README",
                    ],
                    engine=eng,
                )
                self.assertNotEqual(rc_work_refused, 0)

    def test_mcp_schema_and_tools_expose_access_scope_and_read_limit(self) -> None:
        submit_tool = next(tool for tool in TOOLS_SPEC if tool["name"] == "oksoko_work_submit")
        props = submit_tool["inputSchema"]["properties"]
        self.assertIn("read_limit", props)
        self.assertEqual(props["read_limit"]["enum"], ["project"])

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            eng, project_dir, _, _ = _make_engine(root)
            cfg = eng.refresh_config()
            cfg.work_folder_root = str(root)
            save_global_config(eng.paths, cfg)
            eng.refresh_config()

            with mock.patch.dict(os.environ, {"OKSOKO_WEB_PROJECT_ROOT": str(root)}):
                server = OksokoMCPServer(
                    eng,
                    bound_project_path=None,
                    multi_project=True,
                    read_only=True,
                    external_workflows=True,
                    external_owner_fingerprint="a" * 64,
                )
                projects_res = server._projects()
                self.assertIn("access_scope", projects_res)
                self.assertEqual(projects_res["access_scope"]["summary"], READONLY_SUMMARY_EN)

                # Initialize and call oksoko_status and oksoko_work_submit with read_limit="project".
                server.handle_message({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}})
                status_reply = server.handle_message({
                    "jsonrpc": "2.0", "id": 2, "method": "tools/call",
                    "params": {"name": "oksoko_status", "arguments": {"project_path": str(project_dir.resolve())}},
                })
                status_payload = json.loads(status_reply["result"]["content"][0]["text"])
                self.assertIn("access_scope", status_payload)
                self.assertEqual(status_payload["access_scope"]["summary"], READONLY_SUMMARY_EN)

                submit_reply = server.handle_message({
                    "jsonrpc": "2.0", "id": 3, "method": "tools/call",
                    "params": {
                        "name": "oksoko_work_submit",
                        "arguments": {
                            "project_path": str(project_dir.resolve()),
                            "text": "Review README.md",
                            "mode": "auto",
                            "request_id": "mcp-rl-1",
                            "read_limit": "project",
                        },
                    },
                })
                self.assertTrue(submit_reply["result"].get("isError"))
                self.assertIn("account", submit_reply["result"]["content"][0]["text"].lower())

    def test_panel_i18n_and_telegram_texts_are_truthful(self) -> None:
        en_folder = translate("en", "panel.folder_read_only")
        self.assertEqual(en_folder, READONLY_SUMMARY_EN)
        tr_folder = translate("tr", "panel.folder_read_only")
        self.assertIn("diğer dosyaları okuyabilir", tr_folder)

        card = telegram_msg("card", project="project-b", text="check README")
        self.assertIn("diğer dosyaları okuyabilir", card)

    def test_docs_and_both_skills_are_truthful_and_identical(self) -> None:
        skill_root = (ROOT / "skills/oksoko/SKILL.md").read_text(encoding="utf-8")
        skill_pkg = (ROOT / "src/oksoko/assets/skills/oksoko/SKILL.md").read_text(encoding="utf-8")
        self.assertEqual(skill_root, skill_pkg)
        self.assertIn("read_limit", skill_root)
        self.assertIn("other files", skill_root.lower())

        skill_tr = (ROOT / "docs/tr/skills/oksoko/SKILL.tr.md").read_text(encoding="utf-8")
        self.assertIn("read_limit", skill_tr)

        for rel in ("README.md", "SECURITY.md", "docs/SECURITY.md", "KNOWN_LIMITATIONS.md"):
            text = (ROOT / rel).read_text(encoding="utf-8")
            self.assertIn("read-limit", text.lower(), rel)

        for rel in ("docs/tr/README.md", "docs/tr/SECURITY.md", "docs/tr/docs/SECURITY.md", "docs/tr/KNOWN_LIMITATIONS.md"):
            text = (ROOT / rel).read_text(encoding="utf-8")
            self.assertIn("read-limit", text.lower(), rel)


if __name__ == "__main__":
    unittest.main()
