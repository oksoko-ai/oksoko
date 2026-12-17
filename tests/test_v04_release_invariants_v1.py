"""Offline v1 release invariants across the v0.4 public entry points."""

import io
import json
import os
import sqlite3
import sys
import tempfile
import unittest
from contextlib import closing, redirect_stderr, redirect_stdout
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from oksoko.adapters.fake import FakeAdapter, FakeScriptStep
from oksoko.adapters.openai_compat import OpenAICompatFreeTierAdapter, OpenAICompatLocalAdapter
from oksoko.adapters.registry import AdapterRegistry
from oksoko.billing import BillingEvidence
from oksoko.cli import main
from oksoko.config import resolve_paths
from oksoko.conversation import ConversationService
from oksoko.core import OksokoEngine, PolicyViolationError, SubtaskSpec
from oksoko.mcp_server import TOOLS_SPEC
from oksoko.models import Availability, Mode, PermissionScope, QuotaSnapshot, QuotaWindow, TaskStatus
from oksoko.store import SCHEMA_VERSION, StateStore, StoreError
from oksoko.work import WorkService


def rpc(method, request_id, **params):
    return {"jsonrpc": "2.0", "id": request_id, "method": method, "params": params}


class ProjectReleaseInvariants(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.home = self.root / "state"
        self.enterContext(patch.dict(os.environ, {
            "OKSOKO_HOME": str(self.home), "OKSOKO_MANAGED": "", "OKSOKO_MANAGED_ROLE": "",
            "OKSOKO_WEB_PROJECT_ROOT": str(self.root),
        }))
        self.local, self.sibling = self.root / "project", self.root / "project-sibling"
        self.primary = FakeAdapter("fixture-primary")
        self.secondary = FakeAdapter("fixture-secondary")
        self.engine = OksokoEngine(
            paths=resolve_paths(self.home), registry=AdapterRegistry([self.primary, self.secondary]),
        )
        self.store = self.engine.store
        for path, adapter in ((self.local, self.primary), (self.sibling, self.secondary)):
            path.mkdir()
            self.engine.init_project(path, allowed_providers=[adapter.name], auto_failover=False)
            self.engine.update_project_config(path, guardian_enabled=True)

    def run_fixture(self, project=None, prompt="Inspect fixture"):
        task = self.engine.run_managed_task(
            project_path=project or self.local, prompt=prompt, idempotent=True,
        ).task
        self.assertEqual(task.status, TaskStatus.SUCCEEDED)
        return task

    def cli(self, *args, project=None, expected=0, frames=None):
        output, errors = io.StringIO(), io.StringIO()
        binary_output = io.BytesIO()
        with redirect_stdout(output), redirect_stderr(errors):
            if frames is not None:
                binary_input = io.BytesIO(b"".join(
                    frame if isinstance(frame, bytes) else json.dumps(frame).encode() + b"\n"
                    for frame in frames
                ))
                with (patch("sys.stdin", SimpleNamespace(buffer=binary_input)),
                      patch("sys.stdout", SimpleNamespace(buffer=binary_output))):
                    code = main(["--project", str(project or self.local), "--json", *args], engine=self.engine)
            else:
                code = main(["--project", str(project or self.local), "--json", *args], engine=self.engine)
        self.assertEqual(code, expected, errors.getvalue())
        if frames is not None:
            return [json.loads(line) for line in binary_output.getvalue().splitlines()]
        return json.loads(output.getvalue()) if output.getvalue() else errors.getvalue()

    def test_all_control_commands_refuse_each_worker_marker_and_detected_ancestry(self):
        task = self.run_fixture()
        commands = (
            ("trace", task.task_id), ("rerun", task.task_id), ("rerun", task.task_id, "--confirm"),
            ("guardian", "check"), ("route", "explain"), ("memory", "list", "workspace"),
            ("memory", "set", "workspace", "blocked-entry", "must never be stored"),
            ("tui", "--once"), ("acp-serve",),
        )
        before = self.store.list_events()
        memory_before = self.engine.list_memory("workspace", project_path=self.local)
        for marker in ("OKSOKO_MANAGED", "OKSOKO_MANAGED_ROLE"):
            with patch.dict(os.environ, {marker: "1" if marker == "OKSOKO_MANAGED" else "worker"}):
                for command in commands:
                    with self.subTest(marker=marker, command=command):
                        self.assertIn("Managed workers cannot invoke", self.cli(*command, expected=1))

        # Simulate trusted state identifying the process tree after markers were removed.
        with patch.object(StateStore, "is_pid_in_active_worker_tree", return_value=True):
            for command in commands:
                with self.subTest(ancestry=True, command=command):
                    self.assertIn("Managed workers cannot invoke", self.cli(*command, expected=1))
        self.assertEqual(self.store.list_events(), before)
        self.assertEqual(self.engine.list_memory("workspace", project_path=self.local), memory_before)
        self.assertEqual(len(self.primary.calls), 1)

    def test_project_bound_cli_surfaces_do_not_read_sibling_state(self):
        own = self.run_fixture(prompt="Owned task")
        other = self.run_fixture(self.sibling, "Sibling task marker")
        self.engine.set_memory("workspace", "owned-note", "Owned memory", project_path=self.local)
        foreign_note = self.engine.set_memory("workspace", "sibling-note", "Sibling memory", project_path=self.sibling)
        work = WorkService(ConversationService(self.engine), start=False)
        self.addCleanup(work.close)
        own_job, foreign_job = (
            work.submit(None, {"text": text, "request_id": text, "mode": "analysis", "folder": path.name})
            for text, path in (("Owned job", self.local), ("Sibling job marker", self.sibling))
        )
        nested = self.local / "nested"
        nested.mkdir()
        self.engine.init_project(nested, allowed_providers=[self.secondary.name])
        nested_job = work.submit(None, {
            "text": "Nested project marker", "request_id": "nested-job", "mode": "analysis",
            "folder": nested.relative_to(self.root).as_posix(),
        })
        with self.store.transaction() as db:
            db.execute("UPDATE tasks SET status = 'needs_review' WHERE task_id IN (?, ?)", (own.task_id, other.task_id))
        (self.local / "requirements.txt").touch()
        (self.sibling / "Cargo.toml").touch()

        self.cli("trace", own.task_id)
        self.cli("rerun", own.task_id)
        self.assertEqual(self.cli("tui", "--once", "--task", own.task_id)["selected_task"]["task_id"], own.task_id)
        for command in (
            ("trace", other.task_id), ("rerun", other.task_id), ("rerun", other.task_id, "--confirm"),
            ("tui", "--once", "--task", other.task_id), ("tui", "--once", "--job", foreign_job["id"]),
            ("tui", "--once", "--job", nested_job["id"]),
        ):
            with self.subTest(command=command):
                self.assertIn("not found", self.cli(*command, expected=1))
        snapshot = self.cli("tui", "--once", "--job", own_job["id"])
        self.assertEqual([job["id"] for job in snapshot["jobs"]], [own_job["id"]])
        self.assertNotIn(other.task_id, json.dumps(snapshot))

        guardian = self.cli("guardian", "check")
        self.assertEqual(guardian["manifests"], ["requirements.txt"])
        self.assertIn(own.task_id, json.dumps(guardian["findings"]))
        self.assertNotIn(other.task_id, json.dumps(guardian))
        route = self.cli("route", "explain")
        self.assertEqual(route["project_id"], own.project_id)
        self.assertEqual({row["provider"] for row in route["candidates"]}, {self.primary.name})
        self.assertEqual(self.cli("memory", "view", "workspace", "owned-note")["value"], "Owned memory")
        for action in ("list", "export"):
            entries = self.cli("memory", action, "workspace")["entries"]
            checkpoint = self.store.get_latest_checkpoint(own.project_id)
            self.assertEqual({entry["id"] for entry in entries}, {"owned-note", f"checkpoint:{checkpoint.checkpoint_id}"})
        self.cli("memory", "view", "workspace", "sibling-note", expected=1)
        self.cli("memory", "delete", "workspace", "sibling-note", "--confirm", expected=1)
        self.cli("memory", "set", "workspace", "sibling-note", "overwrite",
                 "--expected-version", foreign_note["version"], expected=1)
        self.assertEqual(self.engine.get_memory("workspace", "sibling-note", project_path=self.sibling), foreign_note)

        replies = self.cli("acp-serve", frames=[
            rpc("initialize", 1, protocolVersion=1),
            rpc("session/new", 2, cwd=str(self.local), mcpServers=[]),
            rpc("session/new", 3, cwd=str(self.sibling), mcpServers=[]),
        ])
        self.assertEqual(replies[0]["result"]["protocolVersion"], 1)
        self.assertTrue(replies[1]["result"]["sessionId"])
        self.assertEqual(replies[2]["error"]["code"], -32602)
        self.assertIn("bound project", replies[2]["error"]["message"])
        self.assertEqual(len(self.primary.calls), 1)
        self.assertEqual(len(self.secondary.calls), 1)

    def original_snapshot(self, task):
        return (
            self.store.get_task(task.task_id),
            self.store.list_attempts(task.task_id),
            self.store.list_events(task_id=task.task_id),
            self.store.get_latest_checkpoint(task.project_id),
        )

    def assert_rerun_preserved_source(self, task, before, result):
        self.assertNotEqual(result["task_id"], task.task_id)
        current = self.original_snapshot(task)
        self.assertEqual(current[:3], before[:3])
        checkpoint = before[3]
        self.assertEqual(self.store.get_task_checkpoint(task.project_id, task.task_id, checkpoint.checkpoint_id),
                         checkpoint)
        link, = self.store.list_events(task_id=result["task_id"], event_type="task.rerun_of")
        self.assertEqual(link["payload"]["original_task_id"], task.task_id)

    def test_rerun_obeys_current_quota_reserve(self):
        source = self.run_fixture()
        before = self.original_snapshot(source)
        low = QuotaSnapshot(
            self.primary.name, Availability.AVAILABLE, confidence="high",
            windows=(QuotaWindow("fixture", remaining_pct=10),),
        )
        self.primary.set_quota_snapshot(low)
        self.engine.set_quota_snapshot(low)
        self.engine.update_project_config(self.local, quota_reserves={self.primary.name: 20})
        plan = self.cli("rerun", source.task_id)
        self.assertIsNone(plan["selected_provider"])
        self.assertIn("reserv", json.dumps(plan["candidates"]).lower())
        result = self.cli("rerun", source.task_id, "--confirm", expected=2)
        self.assertEqual(result["status"], "paused_quota")
        self.assertEqual(self.store.list_attempts(result["task_id"]), [])
        self.assertEqual(len(self.primary.calls), 1)
        self.assert_rerun_preserved_source(source, before, result)

    def test_rerun_obeys_updated_allowlist_and_preserves_source(self):
        source = self.run_fixture()
        before = self.original_snapshot(source)
        self.engine.update_project_config(self.local, allowed_providers=[self.secondary.name])
        plan = self.cli("rerun", source.task_id)
        self.assertEqual(plan["candidate_providers"], [self.secondary.name])
        result = self.cli("rerun", source.task_id, "--confirm")
        self.assertEqual(result["director"], self.secondary.name)
        self.assertEqual(len(self.primary.calls), 1)
        self.assertEqual(len(self.secondary.calls), 1)
        self.assert_rerun_preserved_source(source, before, result)

    def test_rerun_rejects_current_paid_billing(self):
        source = self.run_fixture()
        before = self.original_snapshot(source)
        paid = replace(self.primary.discover(), billing=BillingEvidence("paid_api", "Synthetic paid session"))
        with patch.object(self.primary, "discover", return_value=paid):
            plan = self.cli("rerun", source.task_id)
            self.assertIsNone(plan["selected_provider"])
            self.assertIn("paid", json.dumps(plan["candidates"]))
            result = self.cli("rerun", source.task_id, "--confirm", expected=2)
        self.assertEqual(result["status"], "blocked")
        self.assertEqual(self.store.list_attempts(result["task_id"]), [])
        self.assertEqual(len(self.primary.calls), 1)
        self.assert_rerun_preserved_source(source, before, result)

    def test_cancel_rerun_after_pid_registration_prevents_launch(self):
        source = self.run_fixture()
        before = self.original_snapshot(source)
        marker = self.local / "rerun-started"
        self.primary.enqueue(FakeScriptStep(write_file=(marker.name, "unexpected execution")))
        registered = []
        update = self.store.update_attempt_pid

        def cancel_before_authorization(attempt_id, pid, pgid):
            update(attempt_id, pid, pgid)
            rerun, = [task for task in self.store.list_tasks(project_id=source.project_id)
                      if task.task_id != source.task_id]
            registered.append(rerun.task_id)
            self.store.request_task_cancel(rerun.task_id, project_id=source.project_id)

        with patch.object(self.store, "update_attempt_pid", side_effect=cancel_before_authorization):
            result = self.cli("rerun", source.task_id, "--confirm", expected=2)
        self.assertEqual(registered, [result["task_id"]])
        self.assertEqual(result["status"], "canceled")
        attempt, = self.store.list_attempts(result["task_id"])
        self.assertFalse(attempt["launch_authorized"])
        self.assertFalse(attempt["launch_acknowledged"])
        self.assertFalse(marker.exists())
        self.assert_rerun_preserved_source(source, before, result)

    def test_explicit_read_only_mcp_rejects_external_options(self):
        self.assertIn("cannot be combined with --read-only", self.cli(
            "mcp-serve", "--read-only", "--external-worker", self.primary.name, expected=1,
        ))

    def test_read_only_mcp_stdio_exposes_five_tools_and_leaves_state_unchanged(self):
        local, sibling = self.run_fixture(), self.run_fixture(self.sibling)
        notes = self.local / "devam.md"
        notes.write_bytes(b"Operator fixture notes\n")
        (self.sibling / "devam.md").write_text("Sibling notes", encoding="utf-8")
        allowed = {
            "oksoko_status": {"project_path": str(self.local)},
            "oksoko_quota": {},
            "oksoko_read_memory": {"project_path": str(self.local)},
            "oksoko_trace": {"task_id": local.task_id},
            "oksoko_route_explain": {"project_path": str(self.local)},
        }
        frames = [rpc("initialize", 1), rpc("tools/list", 2)]
        read_calls = {index: tool for index, tool in enumerate(allowed, 3)}
        frames.extend(rpc("tools/call", index, name=tool, arguments=allowed[tool])
                      for index, tool in read_calls.items())
        cross_project = {
            "oksoko_status": {"project_path": str(self.sibling)},
            "oksoko_read_memory": {"project_path": str(self.sibling)},
            "oksoko_trace": {"task_id": sibling.task_id},
            "oksoko_route_explain": {"project_path": str(self.sibling)},
        }
        refused = {index: tool for index, tool in enumerate(cross_project, 10)}
        frames.extend(rpc("tools/call", index, name=tool, arguments=cross_project[tool])
                      for index, tool in refused.items())
        values = {
            "project_path": str(self.local), "provider": self.primary.name, "session_id": "fixture-session",
            "fencing_token": 1, "job_id": "ext-" + "a" * 32, "request_id": "fixture-request", "digest": "a" * 64,
            "description": "fixture request", "summary": "fixture checkpoint", "next_step": "inspect",
            "text": "fixture workflow", "mode": "analysis",
        }
        hidden = [spec for spec in TOOLS_SPEC if spec["name"] not in allowed]
        for index, spec in enumerate(hidden, 20):
            tool = spec["name"]
            refused[index] = tool
            arguments = {key: values[key] for key in spec["inputSchema"].get("required", ())}
            frames.append(rpc("tools/call", index, name=tool, arguments=arguments))
        write = rpc("tools/call", 60, name="oksoko_register_session",
                    arguments={"project_path": str(self.local), "provider": self.primary.name})
        frames.extend([
            b'{"jsonrpc":"2.0","method":"tools/call"\n',
            [write],
            {**write, "id": 61, "jsonrpc": "1.0"},
            {**write, "id": 62, "params": []},
            rpc("tools/call", 63, name="oksoko_register_session", arguments=[]),
            {key: value for key, value in write.items() if key != "id"},
            {"jsonrpc": "2.0", "method": "notifications/cancelled", "params": {"requestId": values["job_id"]}},
            rpc("ping", 64),
        ])
        before = {file: file.read_bytes() for file in self.home.rglob("*") if file.is_file()}
        before_notes = notes.read_bytes()
        writes = []

        def forbidden_transaction(*args, **kwargs):
            writes.append("state transaction")
            raise AssertionError("Read-only MCP attempted a state write")

        with patch.object(StateStore, "transaction", side_effect=forbidden_transaction):
            replies = self.cli("mcp-serve", "--read-only", frames=frames)
        self.assertEqual(writes, [])
        by_id = {reply["id"]: reply for reply in replies if reply["id"] is not None}
        self.assertEqual({tool["name"] for tool in by_id[2]["result"]["tools"]}, set(allowed))
        for index, tool in read_calls.items():
            with self.subTest(tool=tool):
                self.assertFalse(by_id[index]["result"]["isError"], by_id[index])
                self.assertNotIn(sibling.task_id, json.dumps(by_id[index]))
                self.assertNotIn("Sibling notes", json.dumps(by_id[index]))
                self.assertNotIn(self.secondary.name, json.dumps(by_id[index]))
        for index, tool in refused.items():
            with self.subTest(refused=tool):
                self.assertTrue("error" in by_id[index] or by_id[index]["result"]["isError"], by_id[index])
                self.assertNotIn("AssertionError", json.dumps(by_id[index]))
        self.assertEqual({reply["error"]["code"] for reply in replies if reply["id"] is None}, {-32700, -32600})
        self.assertEqual([by_id[index]["error"]["code"] for index in (61, 62, 63)], [-32600, -32602, -32602])
        self.assertNotIn(60, by_id)
        self.assertEqual(by_id[64]["result"], {})
        self.assertEqual({file: file.read_bytes() for file in self.home.rglob("*") if file.is_file()}, before)
        self.assertEqual(notes.read_bytes(), before_notes)
        self.assertEqual(len(self.primary.calls), 1)
        self.assertEqual(len(self.secondary.calls), 1)


class AdapterReleaseInvariants(unittest.TestCase):
    secret = "release-fixture-secret"
    output = f"Adapter marker API_KEY={secret}"

    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.project = self.root / "project"
        self.project.mkdir()
        self.enterContext(patch.dict(os.environ, {
            "OKSOKO_MANAGED": "", "OKSOKO_MANAGED_ROLE": "", "OKSOKO_FIXTURE_TIER_TOKEN": self.secret,
        }))
        self.home = self.root / "state"
        self.engine = OksokoEngine(
            paths=resolve_paths(self.home), registry=AdapterRegistry([FakeAdapter("fixture-director")]),
        )

    def check_adapter(self, adapter, dispatched):
        name = adapter.name
        project = self.engine.init_project(self.project, allowed_providers=[name], auto_failover=False)
        store = self.engine.store
        parent = store.create_director_session(
            project.project_id, "fixture-director", Mode.TEAM, permission_scope=PermissionScope.WORKSPACE_WRITE,
        )
        self.addCleanup(store.release_session, parent.session_id)

        def delegate(scope):
            return self.engine.delegate_subtask(
                project_path=self.project, parent_session_id=parent.session_id,
                parent_fencing_token=parent.fencing_token, parent_task_id=None,
                spec=SubtaskSpec("Inspect the fixture", provider=name, permission_scope=scope, timeout_seconds=5),
            )

        paid = replace(adapter.discover(), billing=BillingEvidence("paid_api", "Synthetic paid session"))
        with patch.object(adapter, "discover", return_value=paid):
            with self.assertRaisesRegex(PolicyViolationError, "reported paid usage"):
                delegate(PermissionScope.CHAT_ONLY)
        self.assertFalse(dispatched())
        with self.assertRaisesRegex(PolicyViolationError, "workspace_write"):
            delegate(PermissionScope.WORKSPACE_WRITE)
        self.assertFalse(dispatched())
        result = delegate(PermissionScope.CHAT_ONLY)
        self.assertEqual(result["status"], "succeeded", result)
        self.assertTrue(dispatched())
        self.assertIn("Adapter marker", result["output"])
        self.assertIn("[REDACTED]", result["output"])
        trace = self.engine.get_task_timeline(project.project_id, result["task_id"])
        self.assertNotIn(self.secret, json.dumps({"result": result, "trace": trace}))
        for path in self.home.rglob("*"):
            if path.is_file():
                self.assertNotIn(self.secret.encode(), path.read_bytes(), path.name)

    def check_http_adapter(self, adapter):
        self.engine.registry.register(adapter)
        body = json.dumps({"choices": [{"message": {"role": "assistant", "content": self.output}}]}).encode()
        with (
            patch("oksoko.adapters.openai_compat.socket.getaddrinfo",
                  return_value=[(2, 1, 6, "", ("192.0.2.1", 443))]),
            patch("oksoko.adapters.openai_compat.socket.socket") as socket,
            patch("oksoko.adapters.openai_compat.ssl.SSLContext"),
            patch("oksoko.adapters.openai_compat.http.client.HTTPConnection") as http,
        ):
            connection = http.return_value
            response = connection.getresponse.return_value.__enter__.return_value
            response.status = 200
            response.length = len(body)
            response.getheader.side_effect = lambda name, default=None: default
            response.read.return_value = body
            self.check_adapter(adapter, lambda: socket.called)
            connection.request.assert_called_once()
            self.assertEqual(connection.request.call_args.args[:2], ("POST", "/v1/chat/completions"))

    def test_loopback_adapter_admission_scope_and_redaction(self):
        self.check_http_adapter(OpenAICompatLocalAdapter(
            "local-fixture", base_url="http://127.0.0.1:11434/v1", model="fixture",
        ))

    def test_free_tier_adapter_admission_scope_and_redaction(self):
        self.check_http_adapter(OpenAICompatFreeTierAdapter(
            "free-fixture", base_url="https://provider.invalid/v1", model="fixture",
            credential_env="OKSOKO_FIXTURE_TIER_TOKEN",
        ))

    @unittest.skipUnless(sys.platform.startswith("linux"), "Registered process plugins require Linux procfs")
    def test_registered_process_plugin_admission_scope_and_redaction(self):
        peer = self.root / "peer"
        marker = self.root / "peer-started"
        peer.write_text(
            f"#!{sys.executable} -I\n"
            "import json, sys\n"
            "json.load(sys.stdin)\n"
            f"open({str(marker)!r}, 'w').close()\n"
            f"print(json.dumps({{'version': 1, 'output': {self.output!r}}}))\n",
            encoding="utf-8",
        )
        peer.chmod(0o700)
        self.engine.register_external_plugin(
            "fixture-peer", executable=peer, declared_permissions=["subprocess"], confirm=True,
        )
        self.check_adapter(self.engine.registry.get("fixture-peer"), marker.exists)


class SchemaReleaseInvariants(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()

    def legacy_database(self, version):
        path = self.root / f"v{version}.db"
        fixture = Path(__file__).with_name("fixtures") / "rc9" / "rc8_state.sql"
        with closing(sqlite3.connect(path)) as db:
            db.executescript(fixture.read_text(encoding="utf-8"))
        if version > 2:
            StateStore(path)
        with closing(sqlite3.connect(path)) as db:
            if version > 2:
                db.execute("ALTER TABLE projects DROP COLUMN guardian_enabled")
            if version == 5:
                db.execute("ALTER TABLE attempts DROP COLUMN model")
                db.execute("ALTER TABLE attempts DROP COLUMN effort")
                db.execute("UPDATE attempts SET worker_quota_pool = 'legacy-pool'")
            if version == 6:
                db.execute("UPDATE attempts SET model = 'legacy-model', effort = 'high'")
            db.execute(f"PRAGMA user_version = {version}")
            db.commit()
        return path

    def test_schema_2_5_and_6_migrate_preserving_existing_records(self):
        tables = ("projects", "tasks", "sessions", "attempts", "leases", "checkpoints", "events", "quota_snapshots")
        for version in (2, 5, 6):
            with self.subTest(version=version):
                path = self.legacy_database(version)
                with closing(sqlite3.connect(path)) as db:
                    originals = {}
                    for table in tables:
                        fields = ", ".join(row[1] for row in db.execute(f"PRAGMA table_info({table})"))
                        rows = db.execute(f"SELECT {fields} FROM {table} ORDER BY rowid").fetchall()
                        self.assertTrue(rows, table)
                        originals[table] = (fields, rows)
                    StateStore(path)
                    self.assertEqual(db.execute("PRAGMA user_version").fetchone(), (SCHEMA_VERSION,))
                    self.assertEqual(db.execute("PRAGMA integrity_check").fetchall(), [("ok",)])
                    self.assertEqual(db.execute("PRAGMA foreign_key_check").fetchall(), [])
                    for table, (fields, rows) in originals.items():
                        self.assertEqual(db.execute(f"SELECT {fields} FROM {table} ORDER BY rowid").fetchall(),
                                         rows, table)
                    self.assertEqual(db.execute("SELECT guardian_enabled FROM projects").fetchone(), (0,))
                    expected = ("legacy-model", "high") if version == 6 else (None, None)
                    self.assertEqual(db.execute("SELECT model, effort FROM attempts").fetchone(), expected)
                self.assertEqual(len(StateStore(path, immutable=True).list_tasks()), 2)

    def test_future_schema_is_refused_without_writing_or_downgrading(self):
        path = self.legacy_database(6)
        StateStore(path)
        with closing(sqlite3.connect(path)) as db:
            db.execute(f"PRAGMA user_version = {SCHEMA_VERSION + 1}")
        before = path.read_bytes()
        for options in ({}, {"read_only": True}, {"immutable": True}):
            with self.subTest(options=options):
                with self.assertRaisesRegex(StoreError, "newer version"):
                    StateStore(path, **options)
                self.assertEqual(path.read_bytes(), before)
