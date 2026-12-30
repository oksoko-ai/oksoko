"""Offline MCP task evidence, using only temporary projects and fake adapters."""

import io
import json
import os
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch

from oksoko.adapters.fake import FakeAdapter, FakeScriptStep
from oksoko.adapters.registry import AdapterRegistry
from oksoko.cli import main
from oksoko.config import GlobalConfig, resolve_paths
from oksoko.core import OksokoEngine
from oksoko.external_jobs import supervise_external_job
from oksoko.mcp_server import OksokoMCPServer


class MCPAttributionTests(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.project = root / "projects" / "fixture"
        self.project.mkdir(parents=True)
        (self.project / "README.md").write_text("Fixture", encoding="utf-8")
        self.enterContext(patch.dict(os.environ, {"OKSOKO_WEB_PROJECT_ROOT": str(self.project.parent),
                                                  "OKSOKO_HOME": str(root / "home")}))
        self.worker = FakeAdapter("codex")
        self.engine = OksokoEngine(
            paths=resolve_paths(root / "home"),
            config=GlobalConfig(allowed_providers=["claude", "codex"], max_retries=0),
            registry=AdapterRegistry([FakeAdapter("claude"), self.worker]),
        )
        self.engine.init_project(self.project)
        self.path = {"project_path": str(self.project)}

    def client(self, **options):
        server = OksokoMCPServer(self.engine, bound_project_path=self.project, **options)
        server.handle_message({"jsonrpc": "2.0", "id": 1, "method": "initialize"})
        return server

    def call(self, server, tool, denied=False, **args):
        response = server.handle_message({
            "jsonrpc": "2.0", "id": 2, "method": "tools/call",
            "params": {"name": "oksoko_" + tool, "arguments": args},
        })
        if denied:
            self.assertTrue("error" in response or response["result"]["isError"], response)
            self.assertNotIn("task_evidence", json.dumps(response))
            return response
        result = response["result"]
        self.assertFalse(result["isError"], result)
        return json.loads(result["content"][0]["text"])

    def director(self):
        server = self.client(read_only=False)
        session = self.call(server, "register_session", provider="claude", **self.path)
        return server, dict(self.path, session_id=session["session_id"], fencing_token=session["fencing_token"])

    def test_revocation_after_registration_releases_the_unreturned_lease(self):
        server = self.client(read_only=False)
        register = self.engine.register_director_session

        def disable_after_registration(*args, **kwargs):
            session = register(*args, **kwargs)
            self.engine.disable_adapter("claude")
            return session

        with patch.object(self.engine, "register_director_session", side_effect=disable_after_registration):
            response = self.call(server, "register_session", denied=True, provider="claude", **self.path)
        self.assertIn("UNAUTHORIZED", str(response))
        self.assertNotIn("fencing_token", str(response))
        project = self.engine.require_project(self.project)
        self.assertFalse(self.engine.store.get_lease(project.project_id).active)
        self.assertFalse(server._owned_sessions)
        self.call(server, "status", denied=True, **self.path)
        self.call(server, "register_session", provider="codex", **self.path)
        server.serve_stdio(io.BytesIO(), io.BytesIO())

    def test_replaced_director_cannot_get_cached_worker_output_or_use_other_project_tools(self):
        server, args = self.director()
        request = dict(args, description="Review README", provider="codex", idempotency_key="review")
        completed = self.call(server, "delegate_worker", **request)
        self.engine.registry.unregister("claude")
        self.engine.registry.register(FakeAdapter("claude"))
        with patch.object(self.engine.registry, "safe_probe_quota") as probe:
            for name, params in (("delegate_worker", request), ("status", self.path), ("quota", {}),
                                 ("trace", {"task_id": completed["task_id"]}), ("route_explain", {})):
                with self.subTest(tool=name):
                    result = self.call(server, name, denied=True, **params)
                    self.assertIn("UNAUTHORIZED", str(result))
            probe.assert_not_called()
        self.assertEqual(len(self.worker.calls), 1)
        self.call(server, "close_session", **args)
        self.call(server, "status", denied=True, **self.path)
        self.call(self.client(), "status", **self.path)

    def test_revocation_while_reading_cached_evidence_withholds_the_result(self):
        server, args = self.director()
        request = dict(args, description="Review README", provider="codex", idempotency_key="review")
        self.worker.enqueue(FakeScriptStep(stdout="Private worker response"))
        self.call(server, "delegate_worker", **request)
        evidence = server._project_evidence

        def revoke(*args):
            result = evidence(*args)
            self.engine.update_project_config(self.project, allowed_providers=["codex"])
            return result

        with patch.object(server, "_project_evidence", side_effect=revoke) as collect:
            response = self.call(server, "delegate_worker", denied=True, **request)
            collect.assert_called_once()
        self.assertIn("UNAUTHORIZED", str(response))
        self.assertNotIn("Private worker response", str(response))
        self.assertEqual(len(self.worker.calls), 1)
        self.call(server, "close_session", **args)

    def test_revocation_before_worker_session_or_task_creation_stops_admission(self):
        store = self.engine.store
        for boundary in ("create_worker_session", "create_task"):
            with self.subTest(boundary=boundary):
                server, args = self.director()
                create = getattr(store, boundary)

                def revoke(*args, **kwargs):
                    self.engine.update_project_config(self.project, allowed_providers=["codex"])
                    return create(*args, **kwargs)

                with patch.object(store, boundary, side_effect=revoke) as admission:
                    response = self.call(server, "delegate_worker", denied=True, description="Review",
                                         provider="codex", **args)
                    admission.assert_called_once()
                self.assertIn("UNAUTHORIZED", str(response))
                self.assertEqual(self.worker.calls, [])
                self.assertEqual(store.list_tasks(), [])
                self.call(server, "close_session", **args)
                self.engine.update_project_config(self.project, allowed_providers=["claude", "codex"])

    def test_disabled_director_cannot_launch_an_enabled_worker_at_the_gate(self):
        server, args = self.director()
        store = self.engine.store
        authorize = store.authorize_attempt_launch

        def disable_at_gate(*args, **kwargs):
            self.engine.disable_adapter("claude")
            return authorize(*args, **kwargs)

        with patch.object(store, "authorize_attempt_launch", side_effect=disable_at_gate) as gate:
            response = self.call(server, "delegate_worker", denied=True, description="Review",
                                 provider="codex", **args)
            gate.assert_called_once()
        self.assertIn("UNAUTHORIZED", str(response))
        task, = store.list_tasks()
        self.assertEqual(store.count_attempts(task.task_id), 0)
        self.assertNotEqual(store.get_session(task.session_id).status, "active")
        self.call(server, "close_session", **args)

    def test_revocation_during_quota_probe_prevents_persistence(self):
        server, args = self.director()
        before = self.engine.store.quota_snapshot_records()
        probe = self.engine.registry.safe_probe_quota

        def revoke(*args, **kwargs):
            result = probe(*args, **kwargs)
            self.engine.registry.disable("claude")
            return result

        with patch.object(self.engine.registry, "safe_probe_quota", side_effect=revoke) as probes:
            response = self.call(server, "quota", denied=True)
            probes.assert_called_once()
        self.assertIn("UNAUTHORIZED", str(response))
        self.assertEqual(self.engine.store.quota_snapshot_records(), before)
        self.call(server, "close_session", **args)

    def test_delegation_and_status_distinguish_plans_from_reports(self):
        server = self.client(read_only=False)
        session = self.call(server, "register_session", provider="claude", **self.path)
        args = dict(self.path, session_id=session["session_id"], fencing_token=session["fencing_token"])
        request = dict(args, description="Review README", provider="codex", idempotency_key="review")
        self.call(self.client(), "delegate_worker", denied=True, **request)
        self.call(self.client(read_only=False), "delegate_worker", denied=True, **request)
        result = self.call(server, "delegate_worker", **request)
        evidence = result["task_evidence"]
        self.assertEqual(evidence["task_id"], result["task_id"])
        self.assertEqual(evidence["requested"]["profile"], "codex")
        self.assertEqual(evidence["role"], "worker")
        self.assertEqual(evidence["acknowledged_launches"], 1)
        self.assertIsNone(evidence["provider_call_count"])
        attempt, = evidence["attempts"]
        self.assertIsNone(attempt["reported"]["model"])
        self.assertEqual(attempt["reported_tokens"]["input"], "unknown")
        self.assertGreaterEqual(attempt["elapsed_seconds"], 0)
        with self.engine.store.transaction() as db:
            db.execute("UPDATE attempts SET model='planned', effort='low' WHERE attempt_id=?", (attempt["attempt_id"],))
            db.execute("UPDATE attempt_attribution SET report=?, before_quota=? WHERE attempt_id=?", (
                json.dumps({"model": "runtime", "reasoning_effort": "default", "input_tokens": 0}),
                json.dumps({"observed_at": "2026-01-01T00:00:00Z", "windows": [{"name": "daily",
                            "remaining_pct": 62, "private": "omit-me"}]}), attempt["attempt_id"]))
        self.engine.store.append_event(
            "failover.worker_subtask", "oksoko.core", {"from": "earlier", "to": "codex", "reason": "omit-me"},
            project_id=session["project_id"], task_id=result["task_id"],
        )
        cached = self.call(server, "delegate_worker", **request)
        self.assertEqual(cached["task_evidence"]["latest_handover"], {"from": "earlier", "to": "codex"})
        self.assertTrue(cached["reused_cached"])
        self.assertEqual(len(self.worker.calls), 1)
        self.call(server, "close_session", **args)
        self.call(server, "delegate_worker", denied=True, **request)
        reader = self.client()
        item, = self.call(reader, "status", **self.path)["tasks"]
        trace = self.call(reader, "trace", task_id=result["task_id"])
        self.assertEqual(item["task_evidence"], trace["task_evidence"])
        self.assertEqual(cached["task_evidence"], trace["task_evidence"])
        row, = item["task_evidence"]["attempts"]
        self.assertEqual(row["planned"], {"profile": "codex", "model": "planned", "effort": "low"})
        self.assertEqual(row["reported"], {"profile": None, "model": "runtime", "effort": None})
        self.assertEqual(row["reported_tokens"]["input"], 0)
        self.assertEqual(row["account_quota_observations"][0]["windows"][0]["remaining_pct"], 62)
        self.assertNotIn("omit-me", json.dumps(row))

    def test_completed_delegation_survives_lease_release_but_retry_is_denied(self):
        server = self.client(read_only=False)
        session = self.call(server, "register_session", provider="claude", **self.path)
        request = dict(self.path, session_id=session["session_id"], fencing_token=session["fencing_token"],
                       description="Review README", provider="codex", idempotency_key="review")
        delegate = self.engine.delegate_subtask

        def release_after_completion(**kwargs):
            result = delegate(**kwargs)
            self.engine.store.release_session(session["session_id"])
            return result

        with patch.object(self.engine, "delegate_subtask", side_effect=release_after_completion):
            result = self.call(server, "delegate_worker", **request)
        self.assertEqual(result["status"], "succeeded")
        self.assertEqual(result["task_evidence"]["task_id"], result["task_id"])
        self.call(server, "delegate_worker", denied=True, **request)
        self.assertEqual(len(self.worker.calls), 1)

    def test_owner_receipt_and_dispatch_preview(self):
        flags = ["--external-worker", "codex", "--external-owner-key-file",
                 str(self.project.parent / "unused.key"), "--external-dispatch"]
        output = io.StringIO()
        with redirect_stdout(output):
            self.assertEqual(main(["--json", "--project", str(self.project), "integrate", "--dry-run", *flags]), 0)
        entry = json.loads(output.getvalue())["claude_code (~/.claude.json or .mcp.json)"]["mcpServers"]["oksoko"]
        self.assertEqual(entry["args"][-6:], ["mcp-serve", *flags])

        def launch(request):
            responses = []
            supervise_external_job(self.engine, request, responses.append)
            return responses[0]

        scope = dict(external_worker="codex", external_owner_fingerprint="a" * 64)
        owner = self.client(**scope, external_dispatch=True, external_launcher=launch)
        reader = self.client(**scope)
        job = self.call(owner, "external_job_reserve", request_id="one", description="Review")
        start = dict(job_id=job["job_id"], description="Review")
        self.call(reader, "external_job_start", denied=True, **start)
        self.assertEqual(self.worker.calls, [])
        result = self.call(owner, "external_job_start", **start)
        receipt = self.call(reader, "external_job_receipt", job_id=job["job_id"])
        for response in (result, receipt):
            self.assertEqual(response["job_id"], job["job_id"])
            self.assertEqual(response["worker_profile"], "codex")
        self.assertEqual(result["status"], "starting")
        self.assertNotIn("task_id", result)
        self.assertIsNone(result["task_evidence"])
        self.assertNotIn("result", result)
        self.assertEqual(receipt["status"], "succeeded")
        self.assertEqual(receipt["authorized_launches"], 1)
        self.assertEqual(receipt["task_evidence"]["status"], "succeeded")
        self.assertEqual(receipt["task_evidence"]["acknowledged_launches"], 1)
        self.assertEqual(receipt["task_id"], receipt["task_evidence"]["task_id"])
        self.assertEqual(receipt["task_evidence"]["attempt_count"], 1)
        self.assertEqual(self.call(reader, "status", **self.path)["tasks"], [])
        self.call(reader, "trace", denied=True, task_id=receipt["task_id"])
        other = self.client(external_worker="codex", external_owner_fingerprint="b" * 64,
                            external_dispatch=True, external_launcher=launch)
        with patch.object(other, "_external_launcher") as launcher:
            self.call(other, "external_job_start", denied=True, **start)
            launcher.assert_not_called()
        self.call(other, "external_job_receipt", denied=True, job_id=job["job_id"])

        with self.engine.store.transaction() as db:
            db.execute("UPDATE tasks SET status='canceled' WHERE task_id=?", (receipt["task_id"],))
        self.call(reader, "external_job_receipt", denied=True, job_id=job["job_id"])

    def test_workflow_details_require_owner_and_opt_in(self):
        for name in ("claude", "codex"):
            self.engine.registry.get(name)._dynamic_handler = lambda req, _: FakeScriptStep(
                stdout='{"steps":["Compare cost","Compare quality"]}' if req.working_dir.name == "plan"
                else "Fixture report")
        owner = self.client(external_workflows=True, external_owner_fingerprint="a" * 64)
        job = self.call(owner, "work_submit", mode="analysis", text="Compare approaches", request_id="one")
        service = owner._work_service
        service._run(service._claim())
        basic = self.call(owner, "work_status", job_id=job["id"])
        self.assertNotIn("task_evidence", basic)
        args = dict(job_id=job["id"], include_attribution=True)
        other = self.client(external_workflows=True, external_owner_fingerprint="b" * 64)
        self.call(other, "work_status", denied=True, **args)
        details = self.call(owner, "work_status", **args)
        self.assertEqual(details["who_did_the_work"], basic["who_did_the_work"])
        rows = [row for row in details["task_evidence"] if row["stage"] == "team"]
        self.assertEqual(len(rows), 3)
        self.assertEqual(rows[0]["role"], "director")
        self.assertTrue(all(row["parent_task_id"] == rows[0]["task_id"] for row in rows[1:]))
        self.assertEqual(len({row["attempts"][0]["attempt_id"] for row in rows}), 3)
