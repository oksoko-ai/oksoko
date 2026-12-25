"""Offline tests for read-only multi-project MCP with an empty state ledger."""

import gc
import io
import json
import os
import tempfile
import unittest
from contextlib import redirect_stderr
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from oksoko.cli import main
from oksoko.config import resolve_paths
from oksoko.core import OksokoEngine
from oksoko.mcp_server import OksokoMCPServer
from oksoko.models import Mode, Role, utc_now_iso
from oksoko.store import StateStore, StoreError


MULTI_READ_ONLY = ("mcp-serve", "--multi-project", "--read-only")


def request(request_id, method, **params):
    return {"jsonrpc": "2.0", "id": request_id, "method": method, "params": params}


def tool_call(request_id, name, **arguments):
    return request(request_id, "tools/call", name=f"oksoko_{name}", arguments=arguments)


class EmptyStateMCPTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory(
            dir=os.environ.get("LOCALAPPDATA") if os.name == "nt" else None,
        ))).resolve()
        # Break cyclic OksokoEngine references before TemporaryDirectory cleanup on Windows.
        self.addCleanup(gc.collect)
        self.home = self.root / "home"
        self.project = self.root / "project"
        self.project.mkdir()
        self.enterContext(patch.dict(os.environ, {
            "OKSOKO_HOME": str(self.home), "OKSOKO_MANAGED": "", "OKSOKO_MANAGED_ROLE": "",
        }))
        self.paths = resolve_paths()

    def own_empty_state(self):
        self.home.mkdir(mode=0o700)
        self.paths.ensure_all()
        # Root initialization provisions these directories. Remove them to detect MCP recreating them.
        self.paths.logs_dir.rmdir()
        self.paths.locks_dir.rmdir()

    def assert_no_database_or_runtime_dirs(self):
        for path in (self.paths.db_file, self.paths.logs_dir, self.paths.locks_dir):
            self.assertFalse(os.path.lexists(path), path)

    def cli(self, args, *frames, expected=0):
        incoming = io.BytesIO(b"".join(json.dumps(frame).encode() + b"\n" for frame in frames))
        outgoing, stderr = io.BytesIO(), io.StringIO()
        with (patch("sys.stdin", SimpleNamespace(buffer=incoming)),
              patch("sys.stdout", SimpleNamespace(buffer=outgoing)), redirect_stderr(stderr)):
            code = main(list(args))
        self.assertEqual(code, expected, stderr.getvalue())
        replies = {reply["id"]: reply for reply in map(json.loads, outgoing.getvalue().splitlines())}
        return replies, stderr.getvalue()

    def server(self):
        engine = OksokoEngine(paths=self.paths, require_existing=True, read_only=True, allow_missing_db=True)
        server = OksokoMCPServer(engine, multi_project=True)
        self.assertEqual(server.handle_message(request(1, "initialize"))["result"]["serverInfo"]["name"], "oksoko")
        return server

    def tool_result(self, reply):
        result = reply["result"]
        self.assertFalse(result["isError"], reply)
        return json.loads(result["content"][0]["text"])

    def assert_tool_error(self, reply, message):
        result = reply["result"]
        self.assertTrue(result["isError"], reply)
        self.assertIn(message, result["content"][0]["text"])

    def test_cli_serves_empty_owned_state_without_creating_database(self):
        self.own_empty_state()
        project_tools = ("status", "quota", "trace", "route_explain", "read_memory")
        calls = [tool_call(i, name, project_path=str(self.project), **({"task_id": "absent"} if name == "trace" else {}))
                 for i, name in enumerate(project_tools, start=4)]
        replies, stderr = self.cli(
            MULTI_READ_ONLY, request(1, "initialize"), request(2, "tools/list"), tool_call(3, "projects"), *calls,
        )
        self.assertEqual(stderr, "")
        self.assertEqual(replies[1]["result"]["serverInfo"]["name"], "oksoko")
        self.assertCountEqual([tool["name"] for tool in replies[2]["result"]["tools"]], [
            "oksoko_projects", *(f"oksoko_{name}" for name in project_tools),
        ])
        self.assertEqual(self.tool_result(replies[3]), {"projects": []})
        for call in calls:
            with self.subTest(tool=call["params"]["name"]):
                self.assert_tool_error(replies[call["id"]], "oksoko_projects")
        self.assert_no_database_or_runtime_dirs()

    def test_running_server_discovers_project_registered_after_startup(self):
        self.own_empty_state()
        server = self.server()
        self.assertEqual(self.tool_result(server.handle_message(tool_call(2, "projects"))), {"projects": []})
        self.assert_no_database_or_runtime_dirs()

        writer = OksokoEngine(paths=self.paths)
        project = writer.init_project(self.project)
        row, = self.tool_result(server.handle_message(tool_call(3, "projects")))["projects"]
        self.assertEqual(row["project_id"], project.project_id)
        self.assertEqual(row["canonical_path"], str(self.project))
        status = self.tool_result(server.handle_message(tool_call(4, "status", project_path=str(self.project))))
        self.assertEqual(status["project"]["project_id"], project.project_id)
        self.assertEqual(status["tasks"], [])

    def test_running_server_refuses_calls_once_its_process_tree_belongs_to_a_worker(self):
        self.own_empty_state()
        server = self.server()
        self.assertEqual(self.tool_result(server.handle_message(tool_call(2, "projects"))), {"projects": []})

        writer = OksokoEngine(paths=self.paths)
        project_id = writer.init_project(self.project).project_id
        lead = writer.store.create_director_session(project_id, "fixture", Mode.TEAM)
        worker = writer.store.create_worker_session(project_id, lead.session_id, lead.fencing_token, "fixture")
        task, _ = writer.store.create_task(
            project_id=project_id, session_id=worker.session_id, director_provider="fixture",
            assigned_provider="fixture", role=Role.WORKER, mode=Mode.TEAM, description="Fixture task",
            working_dir=str(self.project),
        )
        with writer.store.transaction() as db:
            db.execute(
                """INSERT INTO attempts (attempt_id, task_id, session_id, provider, attempt_number, status, pid, started_at)
                   VALUES ('fixture-attempt', ?, ?, 'fixture', 1, 'running', ?, ?)""",
                (task.task_id, worker.session_id, os.getpid(), utc_now_iso()),
            )
        self.assert_tool_error(server.handle_message(tool_call(3, "projects")), "Managed workers")
        with writer.store.transaction() as db:
            db.execute("UPDATE attempts SET status = 'failed'")
        row, = self.tool_result(server.handle_message(tool_call(4, "projects")))["projects"]
        self.assertEqual(row["project_id"], project_id)

    def test_absent_roots_are_refused(self):
        _, stderr = self.cli(MULTI_READ_ONLY, expected=1)
        self.assertIn("MCP requires existing state", stderr)
        self.assertFalse(self.home.exists())

    def test_empty_unowned_roots_are_refused_without_creating_any_files(self):
        self.home.mkdir(mode=0o700)
        for root in (self.paths.config_dir, self.paths.data_dir, self.paths.state_dir):
            root.mkdir(mode=0o700)
        before = sorted(self.home.rglob("*"))
        _, stderr = self.cli(MULTI_READ_ONLY, expected=1)
        self.assertIn("MCP requires existing state", stderr)
        self.assertEqual(sorted(self.home.rglob("*")), before)

    def test_other_server_modes_still_require_a_database(self):
        self.own_empty_state()
        bound = ("--project", str(self.project))
        commands = (
            (*bound, "mcp-serve"),
            (*bound, "mcp-serve", "--allow-write"),
            ("mcp-serve", "--multi-project", "--external-workflows", "--external-owner-key-file", "owner.key"),
            (*bound, "acp-serve"),
        )
        with patch("oksoko.cli.load_external_owner_fingerprint", return_value="a" * 64):
            for args in commands:
                with self.subTest(args=args):
                    _, stderr = self.cli(args, expected=1)
                    client = "ACP" if "acp-serve" in args else "MCP"
                    self.assertIn(f"{client} requires existing state", stderr)
        self.assert_no_database_or_runtime_dirs()

    def test_dangling_database_symlink_is_refused(self):
        self.own_empty_state()
        for lazy in (False, True):
            with self.subTest(lazy=lazy):
                server = self.server() if lazy else None
                try:
                    self.paths.db_file.symlink_to(self.paths.data_dir / "missing.db")
                except (OSError, NotImplementedError) as exc:
                    self.skipTest(f"Cannot create a symlink: {exc}")
                try:
                    if server is None:
                        _, stderr = self.cli(MULTI_READ_ONLY, expected=1)
                        self.assertIn("Unsafe state database path", stderr)
                    else:
                        self.assert_tool_error(server.handle_message(tool_call(2, "projects")),
                                               "Unsafe state database path")
                finally:
                    self.paths.db_file.unlink()

    @unittest.skipUnless(os.name == "posix", "POSIX database path types")
    def test_directory_and_hardlinked_file_are_refused(self):
        self.own_empty_state()
        self.paths.db_file.mkdir()
        _, stderr = self.cli(MULTI_READ_ONLY, expected=1)
        self.assertIn("Unsafe state database path", stderr)
        self.paths.db_file.rmdir()

        server = self.server()
        self.paths.db_file.touch()
        (self.root / "hardlink").hardlink_to(self.paths.db_file)
        self.assert_tool_error(server.handle_message(tool_call(2, "projects")), "Unsafe state database path")

    def test_managed_worker_is_refused(self):
        self.own_empty_state()
        with patch.dict(os.environ, {"OKSOKO_MANAGED_ROLE": "worker"}):
            _, stderr = self.cli(MULTI_READ_ONLY, expected=1)
        self.assertIn("Managed workers", stderr)
        self.assert_no_database_or_runtime_dirs()

    def test_allow_missing_requires_read_only_store(self):
        with self.assertRaisesRegex(ValueError, "allow_missing requires read_only=True"):
            StateStore(self.paths.db_file, read_only=False, allow_missing=True)
        self.assertFalse(self.home.exists())

    def test_existing_uninitialized_database_is_refused(self):
        self.own_empty_state()
        self.paths.db_file.touch()
        with self.assertRaisesRegex(StoreError, "requires schema initialization or migration"):
            StateStore(self.paths.db_file, read_only=True, allow_missing=True)
