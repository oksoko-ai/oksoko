"""Regressions for the four RC2 release blockers, using local fixtures only."""

import io
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import patch

from oksoko import git_utils
from oksoko.adapters.agy import AgyAdapter
from oksoko.adapters.claude import ClaudeAdapter
from oksoko.adapters.codex import CodexAdapter
from oksoko.adapters.fake import FakeAdapter, FakeScriptStep
from oksoko.adapters.registry import AdapterRegistry
from oksoko.cli import main as cli_main
from oksoko.config import resolve_paths
from oksoko.core import OksokoEngine, PolicyViolationError, SubtaskSpec
from oksoko.mcp_server import OksokoMCPServer
from oksoko.models import Availability, ErrorKind, Mode, PermissionScope, QuotaSnapshot, QuotaWindow, TaskStatus
from oksoko.runner import ProcessRunner


DISPLAY_LIMIT = 256 * 1024
TRUNCATION_MARKER = "\n...[output truncated by Oksoko]\n"


class FifthRemediationTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.paths = resolve_paths(self.root / "state")

    def git(self, repo, *args):
        return subprocess.run(["git", *args], cwd=repo, check=True, capture_output=True).stdout

    def repo(self, files):
        repo = self.root / "repo"
        repo.mkdir()
        self.git(repo, "init", "-b", "main")
        self.git(repo, "config", "user.name", "Fixture")
        self.git(repo, "config", "user.email", "fixture@example.invalid")
        for name, text in files.items():
            path = repo / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text)
        self.git(repo, "add", ".")
        self.git(repo, "commit", "-m", "Fixture")
        return repo

    def subdir_deliverable(self):
        repo = self.repo({
            "services/api/app.py": "before\n", "services/api/devam.md": "User notes\n",
            "services/web/app.py": "web\n", "README.md": "root\n",
        })
        project = repo / "services/api"
        worker = FakeAdapter("codex", script=[FakeScriptStep(write_file=("app.py", "after\n"))])
        engine = OksokoEngine(paths=self.paths, registry=AdapterRegistry([FakeAdapter("claude"), worker]))
        record = engine.init_project(project, allowed_providers=["claude", "codex"])
        outcome = engine.run_managed_task(
            project_path=project, prompt="Update app", director_provider="claude",
            permission_scope=PermissionScope.WORKSPACE_WRITE,
            subtasks=[SubtaskSpec("Update app", provider="codex", permission_scope=PermissionScope.WORKSPACE_WRITE)],
        )
        self.assertEqual(outcome.task.status, TaskStatus.SUCCEEDED)
        return repo, project, engine, record, outcome.worker_results[0]

    def test_subdirectory_apply_uses_checkout_root_and_preserves_user_changes(self):
        repo, project, engine, _, worker = self.subdir_deliverable()
        bundle = Path(worker["deliverable_path"])
        with self.assertRaisesRegex(git_utils.GitError, "Git checkout root"):
            git_utils.restore_deliverable(bundle, project)
        (repo / "README.md").write_text("staged user edit\n")
        self.git(repo, "add", "README.md")
        (project / "untracked.txt").write_text("untracked user file\n")
        index = self.git(repo, "diff", "--cached", "--binary")
        digest = engine.inspect_deliverable(project, worker["task_id"])["manifest_sha256"]

        with redirect_stdout(io.StringIO()) as stdout:
            code = cli_main(["--json", "--project", str(project), "deliverables", "apply",
                             worker["task_id"], "--confirm", "--expect-manifest-sha256", digest], engine=engine)
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(stdout.getvalue())["applied_files"], ["services/api/app.py"])
        self.assertEqual((project / "app.py").read_text(), "after\n")
        self.assertEqual((project / "devam.md").read_bytes(), b"User notes\n")
        self.assertEqual((project / "untracked.txt").read_text(), "untracked user file\n")
        self.assertEqual((repo / "services/web/app.py").read_text(), "web\n")
        self.assertEqual((repo / "README.md").read_text(), "staged user edit\n")
        self.assertEqual(self.git(repo, "diff", "--cached", "--binary"), index)
        self.assertFalse((project / "services").exists())
        self.assertFalse((project / ".oksoko-restore").exists())
        self.assertTrue((repo / ".git/.oksoko-restore").is_dir())

    def test_subdirectory_apply_refuses_conflicts_and_rolls_back_before_retry(self):
        repo, project, engine, record, worker = self.subdir_deliverable()
        task_id = worker["task_id"]
        digest = engine.inspect_deliverable(project, task_id)["manifest_sha256"]
        target = project.resolve() / "app.py"
        target.write_text("user edit\n")
        with self.assertRaisesRegex(git_utils.GitError, "Restore conflict"):
            engine.apply_deliverable(project, task_id, confirm=True, expected_manifest_sha256=digest)
        self.assertEqual(target.read_text(), "user edit\n")
        self.assertFalse(engine.store.get_lease(record.project_id).active)
        target.write_text("before\n")
        move = git_utils._restore_move

        def fail_publish(root, source, destination, *directories):
            if destination == target and source.name.startswith("new-"):
                raise OSError("fixture publication failure")
            return move(root, source, destination, *directories)

        with patch.object(git_utils, "_restore_move", side_effect=fail_publish):
            with self.assertRaisesRegex(OSError, "fixture publication failure"):
                engine.apply_deliverable(project, task_id, confirm=True, expected_manifest_sha256=digest)
        self.assertEqual(target.read_text(), "before\n")
        self.assertFalse(engine.store.get_lease(record.project_id).active)
        self.assertFalse((repo / ".git/.oksoko-restore/active").exists())
        engine.apply_deliverable(project, task_id, confirm=True, expected_manifest_sha256=digest)
        self.assertEqual(target.read_text(), "after\n")

    def test_restore_verifies_bundle_project_path_inside_shared_checkout(self):
        repo, project, engine, _, worker = self.subdir_deliverable()
        sibling = repo / "services/web"
        other = engine.init_project(sibling, allowed_providers=["claude", "codex"])
        misplaced = self.paths.deliverables_dir / other.project_id / worker["task_id"]
        shutil.copytree(worker["deliverable_path"], misplaced)
        digest = engine.inspect_deliverable(project, worker["task_id"])["manifest_sha256"]
        with self.assertRaisesRegex(PolicyViolationError, git_utils.DELIVERABLE_MANIFEST_CHANGED) as error:
            engine.apply_deliverable(sibling, worker["task_id"], confirm=True, expected_manifest_sha256=digest)
        self.assertIn("different project path", str(error.exception.__cause__.__cause__))
        self.assertEqual((project / "app.py").read_text(), "before\n")
        self.assertEqual((sibling / "app.py").read_text(), "web\n")
        self.assertFalse(engine.store.get_lease(other.project_id).active)

    def test_approved_delivery_remains_single_use_after_clean_reversal(self):
        repo, project, engine, record, worker = self.subdir_deliverable()
        task_id = worker["task_id"]
        digest = engine.inspect_deliverable(project, task_id)["manifest_sha256"]
        result = engine.apply_deliverable(project, task_id, confirm=True, expected_manifest_sha256=digest)
        self.assertEqual(result["applied_count"], 1)
        self.git(repo, "restore", "--", "services/api/app.py")
        reopened = OksokoEngine(paths=self.paths, registry=AdapterRegistry([]))
        args = ["--project", str(project), "deliverables", "apply", task_id,
                "--confirm", "--expect-manifest-sha256", digest]
        with redirect_stderr(io.StringIO()) as stderr:
            self.assertEqual(cli_main(args, engine=reopened), 1)
        self.assertIn("already been applied", stderr.getvalue())
        self.assertEqual((project / "app.py").read_text(), "before\n")
        event, = reopened.store.list_events(project_id=record.project_id, event_type="deliverable.applied")
        self.assertEqual(event["payload"]["manifest_sha256"], digest)
        self.assertEqual(event["task_id"], task_id)
        self.assertFalse(reopened.store.get_lease(record.project_id).active)

    def test_apply_recovers_committed_paths_when_receipt_transaction_is_interrupted(self):
        repo, project, engine, record, worker = self.subdir_deliverable()
        task_id = worker["task_id"]
        digest = engine.inspect_deliverable(project, task_id)["manifest_sha256"]
        append = engine.store.append_event

        def interrupt_receipt(event_type, *args, **kwargs):
            event_id = append(event_type, *args, **kwargs)
            if event_type == "deliverable.applied":
                raise sqlite3.OperationalError("fixture receipt transaction interruption")
            return event_id

        with patch.object(engine.store, "append_event", side_effect=interrupt_receipt):
            with self.assertRaisesRegex(sqlite3.OperationalError, "receipt transaction interruption"):
                engine.apply_deliverable(project, task_id, confirm=True, expected_manifest_sha256=digest)
        self.assertEqual((project / "app.py").read_text(), "after\n")
        self.assertTrue((repo / ".git/.oksoko-restore/active/committed").exists())
        self.assertEqual(engine.store.list_events(project_id=record.project_id, event_type="deliverable.applied"), [])
        self.assertFalse(engine.store.get_lease(record.project_id).active)

        # The committed marker settles the outcome even if the target is back at its base.
        self.git(repo, "restore", "--", "services/api/app.py")
        with patch.object(git_utils, "_stage_restore", side_effect=AssertionError("unexpected republish")):
            result = engine.apply_deliverable(project, task_id, confirm=True, expected_manifest_sha256=digest)
        self.assertEqual(result["applied_files"], ["services/api/app.py"])
        self.assertEqual((project / "app.py").read_text(), "before\n")
        self.assertFalse((repo / ".git/.oksoko-restore/active").exists())
        event, = engine.store.list_events(project_id=record.project_id, event_type="deliverable.applied")
        self.assertEqual(event["payload"]["manifest_sha256"], digest)
        with self.assertRaisesRegex(git_utils.GitError, "already been applied"):
            engine.apply_deliverable(project, task_id, confirm=True, expected_manifest_sha256=digest)

    def test_legacy_application_event_blocks_duplicate_restore(self):
        _, project, engine, record, worker = self.subdir_deliverable()
        task_id = worker["task_id"]
        digest = engine.inspect_deliverable(project, task_id)["manifest_sha256"]
        engine.store.append_event(
            "deliverable.applied", "oksoko.user", {"task_id": task_id, "applied_files": ["services/api/app.py"]},
            project_id=record.project_id, task_id=task_id,
        )
        with self.assertRaisesRegex(git_utils.GitError, "already been applied"):
            engine.apply_deliverable(project, task_id, confirm=True, expected_manifest_sha256=digest)
        self.assertEqual((project / "app.py").read_text(), "before\n")

    def test_apply_retries_after_interruption_during_rollback(self):
        repo, project, engine, record, worker = self.subdir_deliverable()
        task_id = worker["task_id"]
        digest = engine.inspect_deliverable(project, task_id)["manifest_sha256"]
        target = project.resolve() / "app.py"
        original_inode = target.stat().st_ino
        journal = repo / ".git/.oksoko-restore/active"
        move = git_utils._restore_move

        def interrupt_rollback(root, source, destination, *directories):
            if destination == target and source.name == "new-0":
                raise OSError("fixture publication failure")
            move(root, source, destination, *directories)
            if destination == target and source.name == "old-0":
                raise OSError("fixture rollback interruption")

        with patch.object(git_utils, "_restore_move", side_effect=interrupt_rollback):
            with self.assertRaisesRegex(OSError, "rollback interruption"):
                engine.apply_deliverable(project, task_id, confirm=True, expected_manifest_sha256=digest)
        self.assertTrue((journal / "plan.json").exists())
        self.assertFalse((journal / "committed").exists())
        self.assertEqual(target.read_text(), "before\n")
        self.assertEqual(target.stat().st_ino, original_inode)
        self.assertEqual(engine.store.list_events(project_id=record.project_id, event_type="deliverable.applied"), [])
        self.assertFalse(engine.store.get_lease(record.project_id).active)

        result = engine.apply_deliverable(project, task_id, confirm=True, expected_manifest_sha256=digest)
        self.assertEqual(result["applied_files"], ["services/api/app.py"])
        self.assertEqual(target.read_text(), "after\n")
        self.assertFalse(journal.exists())
        event, = engine.store.list_events(project_id=record.project_id, event_type="deliverable.applied")
        self.assertEqual(event["payload"]["manifest_sha256"], digest)

    def test_proactive_handover_keeps_team_review_durable_and_non_replayable(self):
        repo = self.repo({"app.py": "before\n", ".gitignore": "local-output.txt\n"})

        def quota(provider, remaining):
            return QuotaSnapshot(
                provider, Availability.AVAILABLE, source="test", confidence="high",
                windows=(QuotaWindow(name="5h", remaining_pct=remaining),),
            )

        claude = FakeAdapter("claude", quota_snapshot=quota("claude", 3))
        codex = FakeAdapter("codex", quota_snapshot=quota("codex", 90))
        agy = FakeAdapter("agy", quota_snapshot=quota("agy", 70),
                          script=[FakeScriptStep(write_file=("local-output.txt", "fixture output\n")),
                                  FakeScriptStep(write_file=("result.txt", "edit"))])
        engine = OksokoEngine(paths=self.paths, registry=AdapterRegistry([claude, codex, agy]))
        record = engine.init_project(repo, allowed_providers=["claude", "codex", "agy"], auto_failover=True)
        outcome = engine.run_managed_task(
            project_path=repo, prompt="Review TEAM writes", director_provider="claude",
            permission_scope=PermissionScope.WORKSPACE_WRITE,
            subtasks=[
                SubtaskSpec("Write ignored output", provider="agy", permission_scope=PermissionScope.WORKSPACE_WRITE,
                            mandatory=False),
                SubtaskSpec("Later worker", provider="agy", permission_scope=PermissionScope.WORKSPACE_WRITE),
            ],
        )
        self.assertEqual(outcome.director_provider, "codex")
        self.assertEqual(outcome.failovers[0]["scope"], "proactive_director")
        self.assertEqual(outcome.task.status, TaskStatus.NEEDS_REVIEW)
        self.assertEqual(outcome.task.session_id, outcome.session.session_id)
        self.assertEqual(engine.store.get_task(outcome.task.task_id).status, TaskStatus.NEEDS_REVIEW)
        self.assertEqual(engine.store.get_latest_checkpoint(record.project_id).checkpoint_id, outcome.checkpoint_id)
        self.assertFalse(engine.store.get_lease(record.project_id).active)
        worker, sibling = outcome.worker_results
        self.assertEqual(worker["status"], TaskStatus.NEEDS_REVIEW.value)
        self.assertTrue(worker["worktree_preserved"])
        self.assertEqual(sibling["status"], TaskStatus.SUCCEEDED.value)
        self.assertEqual(engine.resume_project(repo, force=True), [])
        self.assertEqual(len(agy.calls), 2)
        self.assertEqual(claude.calls + codex.calls, [])

    def test_managed_workers_cannot_use_operator_reads_or_probe_quota(self):
        a = self.root / "project-a"
        b = self.root / "project-b"
        a.mkdir()
        b.mkdir()
        engine = OksokoEngine(paths=self.paths, registry=AdapterRegistry([FakeAdapter("claude")]))
        engine.init_project(a)
        other = engine.init_project(b)
        commands = [
            ["logs", "--all-projects"], ["logs"], ["status"], ["quota", "show"],
            ["deliverables", "list"], ["deliverables", "inspect", "fixture"],
            ["agents", "list"], ["adapters", "validate"], ["mcp-serve", "--read-only"],
        ]
        operations = [
            lambda: engine.require_project(b), lambda: engine.get_status(b),
            lambda: engine.list_events(project_path=None), lambda: engine.list_events(project_path=b),
            lambda: engine.list_deliverables(b), lambda: engine.inspect_deliverable(b, "fixture"),
            lambda: engine.quota_summary(project_id=other.project_id), engine.refresh_quotas,
            lambda: engine.inspect_adapter("claude"), engine.validate_adapters,
        ]
        with patch.object(engine.registry, "safe_probe_quota", wraps=engine.registry.safe_probe_quota) as probe, \
                patch.object(OksokoMCPServer, "serve_stdio") as serve:
            for marker in ("worker", ""):
                with self.subTest(marker=marker), patch.dict(os.environ, {"OKSOKO_MANAGED_ROLE": marker}), \
                        patch.object(engine.store, "is_pid_in_active_worker_tree",
                                     return_value=not marker) as ancestry:
                    for command in commands:
                        with self.subTest(command=command), redirect_stdout(io.StringIO()) as stdout, \
                                redirect_stderr(io.StringIO()) as stderr:
                            self.assertEqual(cli_main(["--project", str(b), *command], engine=engine), 1)
                            self.assertEqual(stdout.getvalue(), "")
                            self.assertIn("Managed workers", stderr.getvalue())
                    for operation in operations:
                        with self.assertRaisesRegex(PolicyViolationError, "Managed workers"):
                            operation()
                    if not marker:
                        self.assertIn(os.getpgrp(), ancestry.call_args.args[0])
            probe.assert_not_called()
            serve.assert_not_called()

    def test_operator_status_and_mcp_project_and_role_boundaries(self):
        a = self.root / "project-a"
        b = self.root / "project-b"
        a.mkdir()
        b.mkdir()
        engine = OksokoEngine(paths=self.paths, registry=AdapterRegistry([FakeAdapter("claude")]))
        first = engine.init_project(a)
        other = engine.init_project(b)
        lease = engine.store.create_director_session(first.project_id, "claude", Mode.TEAM)
        self.addCleanup(engine.store.release_session, lease.session_id)
        server = OksokoMCPServer(engine, bound_project_path=a, read_only=True)

        def request(target, method, **params):
            return target.handle_message({"jsonrpc": "2.0", "id": 1, "method": method, "params": params})["result"]

        def call(target, name, **arguments):
            return request(target, "tools/call", name=name, arguments=arguments)

        request(server, "initialize")
        self.assertEqual(len(request(server, "tools/list")["tools"]), 5)
        status = call(server, "oksoko_status", project_path=str(a))
        self.assertFalse(status["isError"])
        expected = {"active": True, "provider": "claude"}
        self.assertEqual(json.loads(status["content"][0]["text"])["lease"], expected)
        self.assertEqual(engine.get_status(a)["lease"], expected)
        with redirect_stdout(io.StringIO()) as stdout:
            self.assertEqual(cli_main(["--json", "--project", str(a), "status"], engine=engine), 0)
        self.assertEqual(json.loads(stdout.getvalue())["lease"], expected)
        self.assertTrue(call(server, "oksoko_status", project_path=str(b))["isError"])
        local_events = engine.list_events(project_path=a)
        self.assertTrue(local_events)
        self.assertTrue(all(event["project_id"] == first.project_id for event in local_events))
        self.assertIn(other.project_id, {event["project_id"] for event in engine.list_events(project_path=None)})

        with patch.object(engine.registry, "safe_probe_quota") as probe:
            with patch.dict(os.environ, {"OKSOKO_MANAGED_ROLE": "worker"}):
                worker_server = OksokoMCPServer(engine, bound_project_path=b)
                request(worker_server, "initialize")
                for target in (server, worker_server):
                    self.assertEqual(request(target, "tools/list")["tools"], [])
                    self.assertTrue(call(target, "oksoko_status", project_path=str(a))["isError"])
                    self.assertTrue(call(target, "oksoko_read_memory", project_path=str(a))["isError"])
                    self.assertTrue(call(target, "oksoko_quota")["isError"])
            self.assertTrue(call(worker_server, "oksoko_status", project_path=str(b))["isError"])
            probe.assert_not_called()

    def run_fixture(self, adapter, code, *args):
        return ProcessRunner(self.paths.logs_dir).run(
            [sys.executable, "-B", "-c", code, *args], cwd=self.root, stdout_observer=adapter.stdout_observer(),
        )

    def test_json_document_observers_keep_text_and_identity_through_four_mib(self):
        script = """
import sys
prefix, size = sys.argv[1].encode(), int(sys.argv[2])
suffix = b'"}'
sys.stdout.buffer.write(prefix + b'x' * (size - len(prefix) - len(suffix)) + suffix)
"""
        for adapter, prefix, identity in (
            (ClaudeAdapter(), '{"type":"result","subtype":"success","is_error":false,'
                              '"session_id":"claude-fixture","result":"', "claude-fixture"),
            (AgyAdapter(), '{"status":"success","conversation_id":"agy-fixture","response":"', "agy-fixture"),
        ):
            for size in (300_000, 1_250_000, 4 * 1024 * 1024):
                with self.subTest(adapter=adapter.name, size=size):
                    envelope = prefix.replace("{", "{\n", 1) if size == 300_000 else prefix
                    proc = self.run_fixture(adapter, script, envelope, str(size))
                    result = adapter.parse_output(proc)
                    self.assertTrue(result.ok)
                    self.assertTrue(proc.stdout_truncated)
                    self.assertEqual(proc.stdout_bytes, size)
                    self.assertEqual(result.provider_session_id, identity)
                    self.assertEqual(result.output_text, "x" * DISPLAY_LIMIT + TRUNCATION_MARKER)

    def test_json_document_observers_reject_oversized_and_invalid_terminal_evidence(self):
        for adapter, doc in (
            (ClaudeAdapter(), b'{"type":"result","subtype":"success","is_error":false,"result":"done"}'),
            (AgyAdapter(), b'{"status":"success","conversation_id":"agy-fixture","result":"done"}'),
        ):
            cases = {
                "oversized": f"sys.stdout.buffer.write({doc!r} + b' ' * (4 * 1024 * 1024 + 1 - {len(doc)}))",
                "incomplete": f"sys.stdout.buffer.write({doc[:-1]!r})",
                "missing-terminal": "sys.stdout.buffer.write(b'{\"result\": \"done\"}')",
                "trailing-content": f"sys.stdout.buffer.write({doc!r} + b'{{}}')",
                "invalid-utf8": f"sys.stdout.buffer.write({doc.replace(b'done', bytes([255]))!r})",
                "duplicate-keys": f"sys.stdout.buffer.write({doc[:-1]!r} + b',\"result\":\"repeat\"}}')",
            }
            for case, command in cases.items():
                with self.subTest(adapter=adapter.name, case=case):
                    proc = self.run_fixture(adapter, f"import sys; {command}")
                    self.assertEqual(proc.returncode, 0)
                    self.assertEqual(proc.stdout_validation, (False, None))
                    result = adapter.parse_output(proc)
                    self.assertFalse(result.ok)
                    self.assertEqual(result.error_kind, ErrorKind.PROCESS_ERROR)

    def test_codex_retains_the_jsonl_record_limit(self):
        script = r"""
import sys
sys.stdout.buffer.write(b'{"type":"item.completed","item":{"text":"' + b'x' * (1 << 20) + b'"}}\n')
sys.stdout.buffer.write(b'{"type":"turn.completed","usage":{}}\n')
"""
        adapter = CodexAdapter()
        proc = self.run_fixture(adapter, script)
        self.assertEqual(proc.returncode, 0)
        self.assertEqual(proc.stdout_validation, (False, None))
        self.assertEqual(adapter.parse_output(proc).error_kind, ErrorKind.PROCESS_ERROR)
