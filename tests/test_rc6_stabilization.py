"""Offline release and recovery checks for scoped delivery and control paths."""

import hashlib
import io
import json
import stat
import unittest
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

from oksoko import git_utils
from oksoko.adapters.base import parse_json_terminal
from oksoko.adapters.fake import FakeAdapter, FakeScriptStep
from oksoko.config import GlobalConfig, load_global_config, save_global_config
from oksoko.core import CachedDeliveryError, SubtaskSpec
from oksoko.git_utils import DeliverableScopeError, GitError, restore_deliverable, verify_deliverable
from oksoko.mcp_server import OksokoMCPServer
from oksoko.models import Availability, CapabilitySupport, ErrorKind, Mode, PermissionScope, TaskStatus
from oksoko.quota import QuotaRouter
from oksoko.runner import ProcessResult
from oksoko.security import redact_data
from oksoko.store import FencingTokenError

import test_rc5_stabilization as rc5


WRITE = PermissionScope.WORKSPACE_WRITE


class RC6StabilizationTests(unittest.TestCase):
    setUp = rc5.RC5StabilizationTests.setUp
    git = rc5.RC5StabilizationTests.git
    capture = rc5.RC5StabilizationTests.capture
    worktree = rc5.RC5StabilizationTests.worktree
    engine = rc5.RC5StabilizationTests.engine
    run_task = rc5.RC5StabilizationTests.run_task
    cli = rc5.RC5StabilizationTests.cli
    commit_fixture = rc5.RC5StabilizationTests.commit_fixture

    def test_outside_change_requires_review_and_retains_checkout(self):
        self.commit_fixture(**{"app/source": b"inside", "application/sibling": b"outside"})
        project = self.repo / "app"
        director, worker = FakeAdapter("d"), FakeAdapter("w")
        engine = self.engine(director, worker, register=False)
        engine.init_project(project, allowed_providers=["d", "w"], auto_failover=False)
        capture = git_utils.capture_worktree_deliverable

        def capture_with_local_change(handle, *args, **kwargs):
            (handle.worktree_path / "application" / "sibling").write_text("preserved for review")
            return capture(handle, *args, **kwargs)

        with patch("oksoko.core.capture_worktree_deliverable", side_effect=capture_with_local_change):
            outcome = engine.run_managed_task(
                project_path=project, director_provider="d", prompt="Inspect fixture", permission_scope=WRITE,
                subtasks=[SubtaskSpec("Check app", "w", permission_scope=WRITE, mandatory=False)],
            )
        self.assertEqual(outcome.task.status, TaskStatus.NEEDS_REVIEW)
        child, = engine.store.list_child_tasks(outcome.task.task_id)
        self.assertEqual(child.status, TaskStatus.NEEDS_REVIEW)
        self.assertIsNone(child.deliverable_path)
        self.assertEqual((Path(child.worktree_path) / "application/sibling").read_text(), "preserved for review")
        self.assertEqual((self.repo / "application/sibling").read_bytes(), b"outside")
        self.assertEqual(engine.resume_project(project, force=True), [])
        self.assertFalse(director.calls)

    def test_scope_checks_ignored_staged_paths_and_relative_links(self):
        self.commit_fixture(**{".gitignore": b"*.local\n", "app/source": b"inside", "peer/source": b"outside"})
        handle = git_utils.create_isolated_worktree(self.repo / "app", self.root / "trees", "scope")
        wt = handle.worktree_path
        ignored = wt / "peer/cached.local"
        ignored.write_text("ordinary fixture")
        with self.assertRaises(DeliverableScopeError):
            self.capture(handle)
        ignored.unlink()
        sibling = wt / "peer/source"
        sibling.write_text("staged")
        self.git(wt, "add", "peer/source")
        sibling.write_text("outside")
        with self.assertRaises(DeliverableScopeError):
            self.capture(handle)
        self.git(wt, "restore", "--staged", "peer/source")
        links = wt / "app/links"
        links.mkdir()
        link = links / "local"
        link.symlink_to("../../peer/source")
        with self.assertRaises(DeliverableScopeError):
            self.capture(handle)
        link.unlink()
        link.symlink_to("../source")
        bundle = self.capture(handle)
        self.assertEqual(restore_deliverable(bundle.deliverable_dir, self.repo), ["app/links/local"])
        self.assertEqual((self.repo / "app/links/local").read_text(), "inside")

    def test_legacy_sibling_entry_is_rejected_even_with_valid_checksums(self):
        self.commit_fixture(**{"app/source": b"inside", "application/sibling": b"outside"})
        handle = self.worktree()
        (handle.worktree_path / "application/sibling").write_text("different")
        bundle = self.capture(handle)
        manifest = verify_deliverable(bundle.deliverable_dir)
        manifest["project_rel_path"] = "app"
        raw = json.dumps(manifest).encode()
        bundle.manifest_path.write_bytes(raw)
        (bundle.deliverable_dir / "manifest.sha256").write_text(hashlib.sha256(raw).hexdigest())
        with self.assertRaises(DeliverableScopeError):
            verify_deliverable(bundle.deliverable_dir)
        for scope in (None, Path("app")):
            with self.subTest(scope=scope), self.assertRaises(DeliverableScopeError):
                restore_deliverable(bundle.deliverable_dir, self.repo, project_rel_path=scope)
        self.assertEqual((self.repo / "application/sibling").read_bytes(), b"outside")

    def test_restore_groups_only_entries_under_untracked_project_directory(self):
        project = self.repo / "group/app"
        project.mkdir(parents=True)
        (project.parent / "operator").write_text("mine")
        handle = git_utils.create_isolated_worktree(project, self.root / "trees", "new-scope")
        output = handle.effective_working_dir / "new"
        output.parent.mkdir(parents=True)
        output.write_text("new file")
        bundle = self.capture(handle)
        self.assertEqual(restore_deliverable(bundle.deliverable_dir, self.repo), ["group/app/new"])
        self.assertEqual((project / "new").read_text(), "new file")
        self.assertEqual((project.parent / "operator").read_text(), "mine")

    def queued_team_and_solo(self):
        director = FakeAdapter("d", script=[FakeScriptStep(returncode=1, stderr="429 quota exceeded")],
                               quota_snapshot=rc5.quota("d", 80))
        caps = replace(FakeAdapter("w").capabilities(), director_capable=CapabilitySupport.UNSUPPORTED)
        worker = FakeAdapter("w", script=[FakeScriptStep(write_file=("result", "complete"))],
                             quota_snapshot=rc5.quota("w", 80), capabilities_override=caps)
        engine = self.engine(director, worker)
        team = self.run_task(
            engine, director_provider="d", idempotency_key="team", idempotent=True, permission_scope=WRITE,
            subtasks=[SubtaskSpec("Write", "w", permission_scope=WRITE, idempotent=True)],
        )
        child, = engine.store.list_child_tasks(team.task.task_id)
        self.assertEqual((team.task.status, child.status), (TaskStatus.PAUSED_QUOTA, TaskStatus.SUCCEEDED))
        director.set_quota_snapshot(rc5.quota("d", 0))
        solo = self.run_task(engine, idempotency_key="solo")
        self.assertEqual(solo.task.status, TaskStatus.PAUSED_QUOTA)
        director.set_quota_snapshot(rc5.quota("d", 90))
        return engine, team.task.task_id, child, solo.task.task_id

    def test_resume_quarantines_bad_delivery_and_runs_next_task(self):
        for case in ("changed payload", "missing payload", "malformed manifest"):
            with self.subTest(case=case), patch.object(self, "root", self.root / case):
                engine, parent, child, solo = self.queued_team_and_solo()
                bundle = Path(child.deliverable_path)
                if case == "changed payload":
                    (bundle / "files/result").write_text("changed")
                elif case == "missing payload":
                    (bundle / "files/result").unlink()
                else:
                    raw = b'{"format_version":3,"files":[null]}'
                    (bundle / "manifest.json").write_bytes(raw)
                    (bundle / "manifest.sha256").write_text(hashlib.sha256(raw).hexdigest())
                outcomes = engine.resume_project(self.repo, force=True)
                self.assertEqual([(row.task.task_id, row.task.status) for row in outcomes],
                                 [(parent, TaskStatus.NEEDS_REVIEW), (solo, TaskStatus.SUCCEEDED)])
                self.assertIn("deliverable", outcomes[0].needs_human_action)
                self.assertEqual(engine.store.get_task(child.task_id).status, TaskStatus.SUCCEEDED)
                self.assertEqual(engine.store.count_attempts(child.task_id), 1)
                self.assertEqual(len(engine.registry.get("w").calls), 1)
                self.assertEqual(engine.resume_project(self.repo, force=True), [])

    def test_delivery_is_rechecked_after_queue_preflight(self):
        engine, parent, child, solo = self.queued_team_and_solo()
        verify = engine._verify_cached_delivery
        calls = 0

        def degrade_after_preflight(record):
            nonlocal calls
            calls += 1
            if calls == 2:
                (Path(child.deliverable_path) / "files/result").unlink()
            verify(record)

        with patch.object(engine, "_verify_cached_delivery", side_effect=degrade_after_preflight):
            results = engine.resume_project(self.repo, force=True)
        self.assertEqual(calls, 2)
        self.assertEqual([item.task.task_id for item in results], [parent, solo])
        self.assertEqual([item.task.status for item in results], [TaskStatus.NEEDS_REVIEW, TaskStatus.SUCCEEDED])
        self.assertEqual(engine.store.get_task(child.task_id).status, TaskStatus.SUCCEEDED)
        self.assertEqual(len(engine.registry.get("w").calls), 1)

    def test_terminal_replay_refuses_missing_delivery_without_reexecution(self):
        director, worker = FakeAdapter("d"), FakeAdapter("w", script=[FakeScriptStep(write_file=("result", "done"))])
        engine = self.engine(director, worker)
        options = dict(director_provider="d", permission_scope=WRITE, idempotency_key="finished",
                       subtasks=[SubtaskSpec("Work", "w", permission_scope=WRITE)])
        first = self.run_task(engine, **options)
        child, = engine.store.list_child_tasks(first.task.task_id)
        (Path(child.deliverable_path) / "files/result").unlink()
        with self.assertRaises(CachedDeliveryError):
            self.run_task(engine, **options)
        self.assertEqual(engine.store.get_task(first.task.task_id).status, TaskStatus.SUCCEEDED)
        self.assertEqual((len(director.calls), len(worker.calls)), (1, 1))

    def test_structured_redaction_persists_no_opaque_values_and_keeps_fencing(self):
        fixture = {
            "token": "opaque fixture", "Auth-Token": ["fixture array"],
            "authToken": {"value": "fixture nested"}, "id_token": "opaque fixture", "session_token": 123,
            "authorization": {"principal": "fixture"}, "csrf_token": "opaque fixture",
            "fencing_token": 7, "new_fencing_token": 8, "token_count": 9, "session_id": "fixture-session",
        }
        safe = redact_data(fixture)
        for field in ("token", "Auth-Token", "authToken", "id_token", "session_token", "authorization", "csrf_token"):
            self.assertEqual(safe[field], "[REDACTED]")
        for field in ("fencing_token", "new_fencing_token", "token_count", "session_id"):
            self.assertEqual(safe[field], fixture[field])
        engine = self.engine(FakeAdapter("d"))
        engine.store.append_event("fixture.redaction", "fixture", fixture)
        event, = engine.store.list_events(event_type="fixture.redaction")
        self.assertEqual(event["payload"], safe)
        with patch.object(engine, "list_events", return_value=[{"payload": fixture}]):
            code, payload = self.cli(engine, "logs")
        self.assertEqual(code, 0)
        self.assertEqual(payload["events"][0]["payload"], safe)

        server = OksokoMCPServer(engine, bound_project_path=self.repo, read_only=False)
        server.handle_message({"jsonrpc": "2.0", "id": 1, "method": "initialize"})

        def rpc(name, **arguments):
            args = {"project_path": str(self.repo), **arguments}
            response = server.handle_message({"jsonrpc": "2.0", "id": 2, "method": "tools/call",
                                              "params": {"name": name, "arguments": args}})
            return response["result"]

        issued = rpc("oksoko_register_session", provider="d")
        credentials = json.loads(issued["content"][0]["text"])
        self.assertIs(type(credentials["fencing_token"]), int)
        with patch.object(server, "_call_tool", return_value=fixture):
            response = rpc("oksoko_status")
        self.assertEqual(json.loads(response["content"][0]["text"]), safe)
        session = credentials["session_id"]
        fence = credentials["fencing_token"]
        self.assertTrue(rpc("oksoko_close_session", session_id=session, fencing_token=fence + 1)["isError"])
        self.assertFalse(rpc("oksoko_close_session", session_id=session, fencing_token=fence)["isError"])

    def worker_context(self):
        engine = self.engine(FakeAdapter("d"), FakeAdapter("w"))
        project = engine.require_project(self.repo)
        session = engine.store.create_director_session(project.project_id, "d", Mode.TEAM, permission_scope=WRITE)
        spec = SubtaskSpec("Write fixture", "w", permission_scope=WRITE, idempotency_key="worker")
        request = dict(project_path=self.repo, parent_session_id=session.session_id,
                       parent_fencing_token=session.fencing_token, parent_task_id=None, spec=spec)
        self.addCleanup(engine.store.release_session, session.session_id)
        return engine, project, request

    def test_fenced_reservation_precedes_branch_creation_and_allows_retry(self):
        engine, project, request = self.worker_context()
        writer = engine.registry.get("w")
        writer.enqueue(FakeScriptStep(write_file=("result.txt", "previous edit")))
        first = engine.delegate_subtask(**{**request, "spec": replace(request["spec"], idempotency_key="earlier")})
        kept = Path(first["kept_checkout"])
        transition = engine.store.transition_task

        def fail_reservation(task_id, status, **kwargs):
            if status == TaskStatus.LEASED:
                raise FencingTokenError("injected reservation conflict")
            return transition(task_id, status, **kwargs)

        with patch.object(engine.store, "transition_task", side_effect=fail_reservation), self.assertRaises(FencingTokenError):
            engine.delegate_subtask(**request)
        child = engine.store.find_task_by_idempotency_key(project.project_id, "worker")
        self.assertIsNone(child.worktree_path)
        self.assertFalse((engine.paths.worktrees_dir / project.project_id / child.task_id).exists())
        self.assertEqual(self.git(self.repo, "branch", "--list", f"oksoko/{child.task_id}"), b"")
        self.assertEqual(engine.store.count_attempts(child.task_id), 0)
        engine.registry.get("w").enqueue(FakeScriptStep(write_file=("result.txt", "retried edit")))
        result = engine.delegate_subtask(**request)
        self.assertEqual((result["task_id"], result["status"]), (child.task_id, "succeeded"))
        self.assertNotEqual(result["kept_checkout"], str(kept))
        self.assertEqual((kept / "result.txt").read_text(), "previous edit")
        cached = engine.delegate_subtask(**request)
        self.assertEqual(cached["kept_checkout"], result["kept_checkout"])
        self.assertEqual((Path(cached["kept_checkout"]) / "result.txt").read_text(), "retried edit")

    def test_cancellation_during_reservation_prevents_checkout(self):
        engine, project, request = self.worker_context()
        transition = engine.store.transition_task

        def cancel_reservation(task_id, status, **kwargs):
            if status == TaskStatus.LEASED:
                engine.store.request_task_cancel(task_id, project_id=project.project_id)
            return transition(task_id, status, **kwargs)

        with patch.object(engine.store, "transition_task", side_effect=cancel_reservation):
            result = engine.delegate_subtask(**request)
        child = engine.store.get_task(result["task_id"])
        self.assertEqual(child.status, TaskStatus.CANCELED)
        self.assertIsNone(child.worktree_path)
        self.assertEqual(self.git(self.repo, "branch", "--list", f"oksoko/{child.task_id}"), b"")
        self.assertFalse(engine.registry.get("w").calls)

    def test_partial_checkout_after_reservation_retains_user_files(self):
        engine, project, request = self.worker_context()
        run_git = git_utils._run_git

        def fail_after_git(args, *pos, **kwargs):
            result = run_git(args, *pos, **kwargs)
            if "-b" in args and result.returncode == 0:
                child = engine.store.find_task_by_idempotency_key(project.project_id, "worker")
                (Path(child.worktree_path) / "operator-notes").write_text("keep")
                raise GitError("fixture interrupted creation")
            return result

        with patch.object(git_utils, "_run_git", side_effect=fail_after_git), self.assertRaises(GitError):
            engine.delegate_subtask(**request)
        child = engine.store.find_task_by_idempotency_key(project.project_id, "worker")
        self.assertEqual(child.status, TaskStatus.NEEDS_REVIEW)
        self.assertEqual((Path(child.worktree_path) / "operator-notes").read_text(), "keep")
        self.assertTrue(self.git(self.repo, "branch", "--list", f"oksoko/{child.task_id}"))
        self.assertEqual(engine.delegate_subtask(**request)["status"], "needs_review")
        self.assertFalse(engine.registry.get("w").calls)

    def test_failure_envelope_classifies_only_recognized_terminal_results(self):
        for provider in ("claude", "agy"):
            for flag in (False, None, True):
                for message, expected in (("429 quota exhausted", ErrorKind.QUOTA_EXHAUSTED),
                                          ("401 authentication required", ErrorKind.AUTH_REQUIRED),
                                          ("fixture error", ErrorKind.PROCESS_ERROR)):
                    with self.subTest(provider=provider, flag=flag, expected=expected):
                        end = ({"type": "result", "subtype": "error_during_execution"} if provider == "claude"
                               else {"conversation_id": "fixture", "status": "error"})
                        if flag is not None:
                            end["is_error"] = flag
                        end["result"] = message
                        result = parse_json_terminal(ProcessResult(0, json.dumps(end), "warning", False, False, 0, 1),
                                                     provider)
                        self.assertFalse(result.ok)
                        self.assertEqual(result.error_kind, expected)

        for provider, payload in (
            ("claude", {"type": "result", "subtype": "success", "is_error": False}),
            ("agy", {"status": "completed", "session_id": "fixture"}),
        ):
            payload["result"] = "The document contains the phrase 429 quota exhausted."
            result = parse_json_terminal(ProcessResult(0, json.dumps(payload), "", False, False, 0, 1), provider)
            self.assertTrue(result.ok)

    def test_proactive_denial_precedes_percentage_and_priority(self):
        router = QuotaRouter(GlobalConfig())
        for availability in (Availability.AVAILABLE, Availability.LIMITED):
            for denial in (True, False):
                with self.subTest(availability=availability, denial=denial):
                    observation = replace(rc5.quota("d", 90), provider_denied=denial, availability=availability)
                    self.assertEqual(router.evaluate_proactive_handover("d", observation).action,
                                     "unavailable" if denial else "ok")

    def test_oversized_frame_reports_in_established_framing_and_stops(self):
        engine = self.engine(FakeAdapter("d"))
        message = b'{"jsonrpc":"2.0","id":1,"method":"initialize"}'
        for framed in (False, True):
            with self.subTest(framed=framed):
                prefix = b"Content-Length: " + str(len(message)).encode() + b"\r\n\r\n"
                packet = prefix + message if framed else message + b"\n"
                source = io.BytesIO(packet + (b"x" * 257) + b"\n" + packet)
                writer = io.BytesIO()
                server = OksokoMCPServer(engine, bound_project_path=self.repo, max_frame_bytes=256)
                server.serve_stdio(source, writer)
                output = io.BytesIO(writer.getvalue())
                replies = []
                if framed:
                    for _ in range(2):
                        count = int(output.readline().split(b":", 1)[1])
                        self.assertEqual(output.readline(), b"\r\n")
                        replies.append(json.loads(output.read(count)))
                else:
                    replies.extend(json.loads(output.readline()) for _ in range(2))
                self.assertEqual(replies[0]["id"], 1)
                self.assertEqual(replies[1]["error"]["code"], -32600)
                self.assertEqual(output.read(), b"")

    def test_sgid_journal_parent_keeps_private_access_checks(self):
        self.commit_fixture(**{"file": b"old"})
        handle = self.worktree()
        (handle.worktree_path / "file").write_text("new")
        bundle = self.capture(handle)
        git_dir = self.repo / ".git"
        git_dir.chmod(stat.S_IMODE(git_dir.stat().st_mode) | stat.S_ISGID)
        state = git_dir / ".oksoko-restore"
        state.mkdir(mode=0o700)
        state.chmod(0o2770)
        with self.assertRaisesRegex(GitError, "Unsafe restore state directory"):
            restore_deliverable(bundle.deliverable_dir, self.repo)
        self.assertEqual((self.repo / "file").read_bytes(), b"old")
        state.rmdir()
        self.assertEqual(restore_deliverable(bundle.deliverable_dir, self.repo), ["file"])
        self.assertIn(stat.S_IMODE(state.stat().st_mode), (0o700, 0o2700))
        self.assertEqual((self.repo / "file").read_text(), "new")

    def test_config_rejects_enabled_paid_fallback_on_load_and_save(self):
        self.assertFalse(GlobalConfig.from_dict({}).allow_paid_api_fallback)
        self.assertFalse(GlobalConfig.from_dict({"allow_paid_api_fallback": False}).allow_paid_api_fallback)
        for invalid in (True, "false", None, 1):
            with self.subTest(invalid=invalid), self.assertRaisesRegex(ValueError, "allow_paid_api_fallback"):
                GlobalConfig.from_dict({"allow_paid_api_fallback": invalid})
        engine = self.engine(FakeAdapter("d"))
        save_global_config(engine.paths, GlobalConfig())
        original = engine.paths.config_file.read_bytes()
        with self.assertRaisesRegex(ValueError, "allow_paid_api_fallback"):
            save_global_config(engine.paths, GlobalConfig(allow_paid_api_fallback=True))
        self.assertEqual(engine.paths.config_file.read_bytes(), original)
        engine.paths.config_file.write_text('{"allow_paid_api_fallback":true}')
        with self.assertRaisesRegex(ValueError, "allow_paid_api_fallback"):
            load_global_config(engine.paths)
