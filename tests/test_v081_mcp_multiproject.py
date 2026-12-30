"""Offline multi-project MCP boundary and attribution checks."""

import io
import json
import os
import tempfile
import unittest
from contextlib import chdir, contextmanager, redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import patch

from oksoko.adapters.fake import FakeAdapter
from oksoko.adapters.registry import AdapterRegistry
from oksoko.cli import main
from oksoko.config import GlobalConfig, resolve_paths
from oksoko.core import OksokoEngine
from oksoko.mcp_server import OksokoMCPServer, load_external_owner_fingerprint, render_integration_dry_run
from oksoko.models import Mode, Role
from oksoko.security import SecurityError
from oksoko.store import LeaseConflictError


class MultiProjectTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.first = self.root / "projects" / "first"
        self.second = self.first.with_name("second")
        self.enterContext(patch.dict(os.environ, {
            "OKSOKO_HOME": str(self.root / "home"), "OKSOKO_WEB_PROJECT_ROOT": str(self.first.parent),
        }))
        self.engine = OksokoEngine(
            paths=resolve_paths(), config=GlobalConfig(allowed_providers=["claude", "codex"], max_retries=0),
            registry=AdapterRegistry([FakeAdapter("claude"), FakeAdapter("codex")]),
        )
        for path in (self.first, self.second):
            path.mkdir(parents=True)
            (path / "README.md").write_text("Fixture", encoding="utf-8")
            self.engine.init_project(path)
        self.multi = self.client()

    def client(self, **options):
        server = OksokoMCPServer(self.engine, multi_project="bound_project_path" not in options, **options)
        server.handle_message({"jsonrpc": "2.0", "id": 1, "method": "initialize"})
        return server

    def call(self, server, tool, path=None, *, denied=False, **args):
        if path is not None:
            args["project_path"] = str(path)
        reply = server.handle_message({
            "jsonrpc": "2.0", "id": 2, "method": "tools/call",
            "params": {"name": "oksoko_" + tool, "arguments": args},
        })
        if denied:
            self.assertTrue("error" in reply or reply["result"]["isError"], reply)
            return json.dumps(reply)
        self.assertNotIn("error", reply)
        self.assertFalse(reply["result"]["isError"], reply)
        return json.loads(reply["result"]["content"][0]["text"])

    def test_discovery_and_forgotten_project(self):
        with self.assertRaises(SecurityError):
            OksokoMCPServer(self.engine)
        single = self.client(bound_project_path=self.first)
        self.call(single, "projects", denied=True)
        rows = self.call(self.multi, "projects")["projects"]
        self.assertEqual({x["canonical_path"] for x in rows}, {str(self.first), str(self.second)})
        row = next(x for x in rows if x["canonical_path"] == str(self.first))
        self.assertEqual(set(row), {"project_id", "name", "canonical_path", "workspace_type",
                                    "allowed_providers", "identity_status"})
        self.assertEqual(row["identity_status"], "ok")
        self.engine.forget_project(self.second, confirm=True)
        self.assertEqual(self.call(self.multi, "projects")["projects"], [row])
        self.call(self.multi, "status", self.second, denied=True)

    def test_schema_and_explicit_selection(self):
        schemas = {t["name"]: t["inputSchema"] for t in self.multi._visible_tools()}
        for tool in ("status", "read_memory", "trace", "route_explain", "quota"):
            self.assertIn("project_path", schemas["oksoko_" + tool]["required"])
            args = {"task_id": "absent"} if tool == "trace" else {}
            for path in (None, "", self.root, self.root / "missing"):
                self.assertIn("oksoko_projects", self.call(self.multi, tool, path, denied=True, **args))
        single = self.client(bound_project_path=self.first)
        trace = next(t for t in single._visible_tools() if t["name"] == "oksoko_trace")
        self.assertEqual(trace["inputSchema"]["required"], ["task_id"])
        for path in (self.second, self.first):
            self.assertEqual(self.call(self.multi, "status", path)["project"]["canonical_path"], str(path))
        with patch.object(self.engine.store, "get_project_by_path", side_effect=LeaseConflictError("ambiguous")):
            self.assertIn("oksoko_projects", self.call(self.multi, "status", self.first, denied=True))

    def test_missing_changed_and_redirected_directories(self):
        self.first.rename(self.root / "old")
        self.second.rename(self.root / "other")
        self.first.mkdir()
        rows = self.call(self.multi, "projects")["projects"]
        self.assertEqual({r["canonical_path"]: r["identity_status"] for r in rows},
                         {str(self.first): "changed_identity", str(self.second): "missing"})
        for path in (self.first, self.second):
            self.assertIn("oksoko_projects", self.call(self.multi, "read_memory", path, denied=True))
        self.first.rmdir()
        self.first.symlink_to(self.second, target_is_directory=True)
        (self.root / "other").rename(self.second)
        self.assertIn("oksoko_projects", self.call(self.multi, "status", self.first, denied=True))

    def test_trace_and_status_are_project_scoped(self):
        project = self.engine.require_project(self.first)
        store = self.engine.store
        session = store.create_director_session(project.project_id, "codex", Mode.SOLO)
        task, _ = store.create_task(
            project_id=project.project_id, session_id=session.session_id, director_provider="codex",
            assigned_provider="codex", role=Role.DIRECTOR, mode=Mode.SOLO, description="Review",
            working_dir=str(self.first), execution_spec={"requested_provider": "claude", "model": "request"},
        )
        store.release_session(session.session_id)
        store.append_event("lease.transferred", "oksoko.core", {
            "from_provider": "claude", "to_provider": "codex", "reason": "quota_exhausted",
        }, project_id=project.project_id, task_id=task.task_id)
        args = {"task_id": task.task_id}
        for server in (self.multi, self.client(bound_project_path=self.first)):
            self.call(server, "trace", self.second, denied=True, **args)
            evidence = self.call(server, "trace", self.first, **args)["task_evidence"]
            self.assertEqual(evidence["requested"], {"profile": "claude", "model": "request", "effort": None})
            self.assertEqual(evidence["assigned_profile"], "codex")
            self.assertEqual(evidence["handover_reason"], "quota_exhausted")
            self.assertEqual(evidence["attempts"], [])
            self.assertEqual(self.call(server, "status", self.first)["tasks"][0]["task_evidence"], evidence)

    def test_worker_and_control_restrictions(self):
        for options in ({"read_only": False}, {"allow_workspace_write": True}, {"external_dispatch": True},
                        {"external_worker": "codex"}):
            with self.assertRaises(SecurityError):
                self.client(**options)
        with patch.object(self.engine, "is_managed_worker_context", return_value=True):
            worker = self.client()
            self.assertEqual(worker._visible_tools(), [])
            self.call(worker, "projects", denied=True)
            with self.assertRaises(SecurityError):
                self.client(external_workflows=True, external_owner_fingerprint="a" * 64)
        self.assertEqual(worker._visible_tools(), [])
        with redirect_stderr(io.StringIO()), patch("oksoko.cli.is_managed_worker_readonly", return_value=True):
            self.assertEqual(main(["mcp-serve", "--multi-project", "--external-workflows",
                                   "--external-owner-key-file", str(self.root / "unused")]), 1)
            self.assertEqual(main(["integrate", "--multi-project"]), 1)

    def test_cli_and_pinned_integration(self):
        entry = render_integration_dry_run(multi_project=True)["antigravity_cli (mcp_config.json)"]["mcpServers"]["oksoko"]
        self.assertEqual(entry["args"][-3:], ["mcp-serve", "--multi-project", "--read-only"])
        self.assertNotIn("--project", entry["args"])
        self.assertEqual(entry["env"]["OKSOKO_HOME"], str(self.root / "home"))
        output = io.StringIO()
        with redirect_stdout(output):
            self.assertEqual(main(["--json", "integrate", "--multi-project", "--dry-run"]), 0)
        self.assertNotIn("--project", output.getvalue())
        with patch.object(OksokoMCPServer, "serve_stdio") as serve, redirect_stderr(io.StringIO()):
            for flag in ("--allow-write", "--allow-workspace-write", "--external-dispatch", "--external-workflows"):
                self.assertEqual(main(["mcp-serve", "--multi-project", flag], engine=self.engine), 1)
            self.assertEqual(main(["integrate", "--multi-project", "--external-dispatch"], engine=self.engine), 1)
            serve.assert_not_called()
            self.assertEqual(main(["mcp-serve", "--multi-project"], engine=self.engine), 0)
            serve.assert_called_once()

    @unittest.skipIf(os.name == "nt", "POSIX permissions")
    def test_owner_key_without_project(self):
        path = self.root / "owner"
        path.write_bytes(b"a" * 64)
        path.chmod(0o600)
        with chdir(self.root), self.assertRaises(SecurityError):
            load_external_owner_fingerprint(path)
        with chdir(self.first):
            self.assertEqual(len(load_external_owner_fingerprint(path)), 64)
            path.chmod(0o644)
            with self.assertRaises(SecurityError):
                load_external_owner_fingerprint(path)
            path.chmod(0o600)
            path.write_bytes(b"A" * 64)
            with self.assertRaises(SecurityError):
                load_external_owner_fingerprint(path)
            path.write_bytes(b"a" * 64)
            (self.root / "link").hardlink_to(path)
            with self.assertRaises(SecurityError):
                load_external_owner_fingerprint(path)

    def test_stdio_work_submit_refuses_rebound_directory_before_service_admission(self):
        owner = self.client(bound_project_path=self.first, external_workflows=True,
                            external_owner_fingerprint="a" * 64)
        self.call(owner, "work_list")
        service = owner._work_service
        submit = service.submit
        rebound = []

        def replace_directory(*args, **kwargs):
            self.first.rename(self.first.with_name("original"))
            self.first.mkdir()
            rebound.append(self.engine.rebind_project(self.first, confirm=True)["rebound"])
            return submit(*args, **kwargs)

        request = {"jsonrpc": "2.0", "id": 2, "method": "tools/call",
                   "params": {"name": "oksoko_work_submit",
                              "arguments": {"mode": "analysis", "text": "Review", "request_id": "one"}}}
        out = io.BytesIO()
        with patch.object(service, "submit", side_effect=replace_directory):
            owner.serve_stdio(io.BytesIO((json.dumps(request) + "\n").encode()), out)
        self.assertEqual(rebound, [True])
        self.assertTrue(json.loads(out.getvalue())["result"]["isError"])
        with service.conversations._database() as db:
            for table in ("panel_work", "chats"):
                self.assertEqual(db.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0], 0)

    def test_work_submit_rechecks_grants_under_settings_lock_through_commit(self):
        owner = self.client(external_workflows=True, external_owner_fingerprint="a" * 64)
        self.call(owner, "work_list", self.first)
        service = owner._work_service
        store = self.engine.store
        request = {"mode": "analysis", "text": "Review", "request_id": "one"}
        lock = store.project_settings_lock
        row = service._row
        transactions = []

        def capture(connection, *args, **kwargs):
            transactions.append(connection)
            return row(connection, *args, **kwargs)

        @contextmanager
        def settings(project_id):
            if len(transactions) == 1:
                store.update_project_settings(project_id, allowed_providers=["codex"])
            with lock(project_id):
                self.assertTrue(transactions[-1].in_transaction)
                yield
                self.assertFalse(transactions[-1].in_transaction)

        with (patch.object(store, "project_settings_lock", side_effect=settings),
              patch.object(service, "_row", side_effect=capture)):
            denied = self.call(owner, "work_submit", self.first, denied=True, **request)
            self.assertIn("UNAUTHORIZED", denied)
            self.assertFalse(service._wake.is_set())
            with service.conversations._database() as db:
                for table in ("panel_work", "chats"):
                    self.assertEqual(db.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0], 0)
            job = self.call(owner, "work_submit", self.first, **request)
            self.assertEqual(job["status"], "queued")

    def test_work_submit_rolls_back_late_swap_and_checks_replay(self):
        owner = self.client(external_workflows=True, external_owner_fingerprint="a" * 64)
        self.call(owner, "work_list", self.first)
        service = owner._work_service
        request = {"mode": "analysis", "text": "Review", "request_id": "one"}
        original = self.first.with_name("original")

        bind = service.folders.bind

        def transient_swap(path):
            self.first.rename(original)
            self.first.mkdir()
            try:
                return bind(path)
            finally:
                self.first.rmdir()
                original.rename(self.first)

        # Rechecking only the current path would miss this replacement binding.
        with (patch.object(service.folders, "bind", side_effect=transient_swap),
              patch.object(service, "folder_project") as lookup):
            denied = self.call(owner, "work_submit", self.first, denied=True, **request)
            self.assertIn("UNAUTHORIZED", denied)
            lookup.assert_not_called()

        def swap_after(operation):
            def swap(*args, **kwargs):
                result = operation(*args, **kwargs)
                self.first.rename(original)
                self.first.mkdir()
                return result
            return swap

        with patch.object(service, "_row", side_effect=swap_after(service._row)):
            self.call(owner, "work_submit", self.first, denied=True, **request)
        self.first.rmdir()
        original.rename(self.first)
        with service.conversations._database() as db:
            for table in ("panel_work", "chats"):
                self.assertEqual(db.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0], 0)
        job = self.call(owner, "work_submit", self.first, **request)
        with patch.object(service, "_public", side_effect=swap_after(service._public)), \
                patch.object(service, "present") as present:
            self.call(owner, "work_submit", self.first, denied=True, **request)
            present.assert_not_called()
        self.first.rmdir()
        original.rename(self.first)
        self.assertEqual(self.call(owner, "work_submit", self.first, **request)["id"], job["id"])

    def test_owned_workflow_attribution_and_isolation(self):
        owner = self.client(external_workflows=True, external_owner_fingerprint="a" * 64)
        request = {"mode": "analysis", "text": "Review", "request_id": "one"}
        self.call(owner, "work_submit", denied=True, **request)
        job = self.call(owner, "work_submit", self.first, **request)
        owner._work_service._run(owner._work_service._claim())
        self.call(owner, "work_status", self.second, job_id=job["id"], denied=True)
        self.assertEqual(self.call(owner, "work_list", self.second)["jobs"], [])
        item, = self.call(owner, "work_list", self.first)["jobs"]
        details = self.call(owner, "work_status", self.first, job_id=job["id"])
        self.assertEqual(item["task_attribution"], details["task_attribution"])
        row = item["task_attribution"][0]
        self.assertIn("requested", row)
        self.assertIsNone(row["handover_reason"])
        attempt = row["attempts"][0]
        self.assertTrue(attempt["planned"]["profile"])
        self.assertEqual(attempt["reported"], {"profile": None, "model": None, "effort": None})
        self.assertIn("account_quota_observations", attempt)
