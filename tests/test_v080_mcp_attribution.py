"""Offline MCP task evidence, using only temporary projects and fake adapters."""

import io
import json
import os
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch

from oksoko.adapters.codex import CodexAdapter
from oksoko.adapters.fake import FakeAdapter, FakeScriptStep
from oksoko.adapters.registry import AdapterRegistry
from oksoko.cli import main
from oksoko.config import GlobalConfig, resolve_paths
from oksoko.core import OksokoEngine
from oksoko.external_jobs import supervise_external_job
from oksoko.mcp_server import OksokoMCPServer
from oksoko.platform import get_platform
from oksoko.security import redact_data
from oksoko.store import FencingTokenError, StateStore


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

    def test_legacy_grants_survive_upgrade_and_revocation_survives_reopen(self):
        store = self.engine.store
        project = self.engine.require_project(self.project)
        with store.transaction() as tx:
            tx.execute("ALTER TABLE projects RENAME COLUMN provider_grants_json TO unused_legacy_column")
        legacy = StateStore(store.db_path, read_only=True).get_project(project.project_id)
        director = self.engine.director_admission(legacy, "claude")
        upgraded = StateStore(store.db_path)
        upgraded.verify_admission(director)
        upgraded.update_project_settings(project.project_id, allowed_providers=["codex"])
        upgraded.update_project_settings(project.project_id, allowed_providers=["claude", "codex"])
        with self.assertRaises(FencingTokenError):
            StateStore(store.db_path).verify_admission(director)

    def test_remove_and_readd_before_checkpoint_write_prevents_publication(self):
        server, args = self.director()
        store = self.engine.store
        save = store.save_checkpoint

        def replace_grant(*a, **kwargs):
            self.engine.update_project_config(self.project, allowed_providers=["codex"])
            self.engine.update_project_config(self.project, allowed_providers=["claude", "codex"])
            return save(*a, **kwargs)

        with patch.object(store, "save_checkpoint", side_effect=replace_grant) as writer:
            self.call(server, "checkpoint", denied=True, summary="stale", next_step="stop", **args)
            writer.assert_called_once()
        self.assertFalse(store.list_events(event_type="checkpoint.saved"))
        self.assertIsNone(store.get_latest_checkpoint(server._director.project_id))
        self.call(server, "close_session", **args)

    def test_remove_and_readd_without_intervening_calls_requires_new_registration(self):
        for change in (self.engine.update_project_config, self.engine.init_project):
            with self.subTest(change=change.__name__):
                server, args = self.director()
                change(self.project, allowed_providers=["codex"])
                change(self.project, allowed_providers=["claude", "codex"])
                with patch.object(self.engine.registry, "safe_probe_quota") as probe:
                    for tool, params in (
                        ("checkpoint", dict(args, summary="stale", next_step="stop")),
                        ("delegate_worker", dict(args, description="stale", provider="codex")),
                        ("quota", {}), ("status", self.path),
                    ):
                        self.assertIn("UNAUTHORIZED", str(self.call(server, tool, denied=True, **params)))
                    probe.assert_not_called()
                self.assertFalse(self.worker.calls)
                self.assertIsNone(self.engine.store.get_latest_checkpoint(server._director.project_id))
                self.call(server, "close_session", **args)
                self.call(server, "register_session", provider="claude", **self.path)
                server.serve_stdio(io.BytesIO(), io.BytesIO())

    def test_worker_removal_during_probe_or_write_withholds_quota(self):
        for boundary in ("probe", "write"):
            with self.subTest(boundary=boundary):
                server, args = self.director()
                store = self.engine.store
                before = store.get_quota_snapshot("codex")
                probe = self.engine.registry.safe_probe_quota
                save = store.save_quota_snapshot

                def observe(name, **kwargs):
                    observation = probe(name, **kwargs)
                    if name == "codex" and boundary == "probe":
                        self.engine.update_project_config(self.project, allowed_providers=["claude"])
                    return observation

                def persist(snapshot, **kwargs):
                    if snapshot.provider == "codex" and boundary == "write":
                        self.engine.update_project_config(self.project, allowed_providers=["claude"])
                    return save(snapshot, **kwargs)

                with patch.object(self.engine.registry, "safe_probe_quota", side_effect=observe), \
                        patch.object(store, "save_quota_snapshot", side_effect=persist) as writes:
                    response = self.call(server, "quota", denied=True)
                self.assertIn("UNAUTHORIZED", str(response))
                self.assertNotIn("codex", str(response))
                self.assertEqual(len(writes.call_args_list), 1 if boundary == "probe" else 2)
                self.assertEqual(store.get_quota_snapshot("codex"), before)
                self.assertEqual(set(self.call(server, "quota")["quotas"]), {"claude"})
                self.call(server, "close_session", **args)
                self.engine.update_project_config(self.project, allowed_providers=["claude", "codex"])

    def test_quota_result_rechecked_after_summary_and_before_next_probe(self):
        server, args = self.director()
        summarize = self.engine.quota_summary

        def narrow(**kwargs):
            result = summarize(**kwargs)
            self.engine.update_project_config(self.project, allowed_providers=["claude"])
            return result

        with patch.object(self.engine, "quota_summary", side_effect=narrow):
            self.assertNotIn("codex", str(self.call(server, "quota", denied=True)))
        self.engine.update_project_config(self.project, allowed_providers=["claude", "codex"])
        probe = self.engine.registry.safe_probe_quota

        def remove_next(name):
            self.engine.update_project_config(self.project, allowed_providers=["claude"])
            return probe(name)

        with patch.object(self.engine.registry, "safe_probe_quota", side_effect=remove_next) as probes:
            self.call(server, "quota", denied=True)
            probes.assert_called_once_with("claude")
        self.call(server, "close_session", **args)

    def test_quota_without_director_retains_original_grants_through_response(self):
        summarize = self.engine.quota_summary

        def rotate_grant(**kwargs):
            result = summarize(**kwargs)
            self.engine.update_project_config(self.project, allowed_providers=["claude"])
            self.engine.update_project_config(self.project, allowed_providers=["claude", "codex"])
            return result

        for options in ({}, {"multi_project": True}, {"read_only": False}):
            with self.subTest(options=options):
                server = self.client(**options)
                args = self.path if server.multi_project else {}
                with patch.object(self.engine, "quota_summary", side_effect=rotate_grant) as summary:
                    response = self.call(server, "quota", denied=True, **args)
                    summary.assert_called_once()
                self.assertIn("UNAUTHORIZED", str(response))
                self.assertNotIn("codex", str(response))
                self.assertEqual(set(self.call(server, "quota", **args)["quotas"]), {"claude", "codex"})
                if server.read_only:
                    self.assertFalse(self.engine.store.quota_snapshot_records())

    def test_replaced_or_rebound_directory_denies_old_connections_before_any_probe(self):
        reader = self.client()
        writer = self.client(read_only=False)
        self.project.rename(self.project.with_name("original"))
        with patch.object(self.engine.registry, "safe_probe_quota") as probe:
            for state in ("missing", "replaced", "rebound"):
                with self.subTest(state=state):
                    if state == "replaced":
                        self.project.mkdir()
                    if state == "rebound":
                        self.assertTrue(self.engine.store.rebind_project_directory(self.project)["rebound"])
                    for server in (reader, writer):
                        server.handle_message({"jsonrpc": "2.0", "id": 3, "method": "initialize"})
                        self.call(server, "quota", denied=True)
                        self.call(server, "read_memory", mode="summary", denied=True, **self.path)
                    self.call(writer, "register_session", provider="claude", denied=True, **self.path)
            probe.assert_not_called()
        self.assertEqual(set(self.call(self.client(), "quota")["quotas"]), {"claude", "codex"})
        self.assertFalse(self.engine.store.quota_snapshot_records())

    def test_rebind_before_registration_discovery_cannot_probe_the_new_directory(self):
        server = self.client(read_only=False)
        register = self.engine.register_director_session

        def rebind(*args, **kwargs):
            self.project.rename(self.project.with_name("original"))
            self.project.mkdir()
            self.assertTrue(self.engine.store.rebind_project_directory(self.project)["rebound"])
            return register(*args, **kwargs)

        with (patch.object(self.engine, "register_director_session", side_effect=rebind) as registration,
              patch.object(self.engine.registry, "safe_discover") as discovery,
              patch.object(self.engine.registry, "safe_probe_quota") as probe):
            denied = self.call(server, "register_session", denied=True, provider="claude", **self.path)
        registration.assert_called_once()
        self.assertIn("UNAUTHORIZED", str(denied))
        discovery.assert_not_called()
        probe.assert_not_called()

    def test_directory_change_stops_probe_batch_and_rolls_back_inflight_snapshot(self):
        store = self.engine.store
        probe = self.engine.registry.safe_probe_quota
        write = store._write_quota_snapshot
        original = self.project.with_name("original")
        for boundary in ("single", "multi", "writable", "commit"):
            with self.subTest(boundary=boundary):
                server = self.client(multi_project=boundary == "multi", read_only=boundary in ("single", "multi"))

                def replace_directory(*args, **kwargs):
                    result = (write if boundary == "commit" else probe)(*args, **kwargs)
                    self.project.rename(original)
                    self.project.mkdir()
                    return result

                with (patch.object(store, "_write_quota_snapshot", side_effect=(
                        replace_directory if boundary == "commit" else write)) as writes,
                      patch.object(self.engine.registry, "safe_probe_quota", side_effect=(
                          probe if boundary == "commit" else replace_directory)) as probes):
                    response = self.call(server, "quota", denied=True, **(self.path if server.multi_project else {}))
                probes.assert_called_once_with("claude")
                self.assertEqual(writes.call_count, int(boundary == "commit"))
                self.assertIn("UNAUTHORIZED", str(response))
                self.assertNotIn("quotas", str(response))
                self.assertFalse(store.quota_snapshot_records())
                self.project.rmdir()
                original.rename(self.project)

    def test_director_lease_lost_during_quota_stops_probes_and_denies_later_reads(self):
        server, session = self.director()
        store = self.engine.store
        before = store.quota_snapshot_records()
        probe = self.engine.registry.safe_probe_quota

        def release(name):
            observed = probe(name)
            store.release_session(session["session_id"])
            return observed

        with patch.object(self.engine.registry, "safe_probe_quota", side_effect=release) as probes:
            self.call(server, "quota", denied=True)
            for name, args in (("quota", {}), ("status", self.path), ("route_explain", {}),
                               ("read_memory", self.path)):
                self.call(server, name, denied=True, **args)
            probes.assert_called_once_with("claude")
        self.assertEqual(store.quota_snapshot_records(), before)

    def test_external_preflight_and_receipt_recheck_the_original_authority(self):
        server = self.client(external_worker="codex", external_owner_fingerprint="a" * 64)
        receipt = self.call(server, "external_job_reserve", request_id="one", description="Read")

        def revoke(data):
            serialized = redact_data(data)
            if "cached_quota_observation" in data:
                self.engine.registry.register(FakeAdapter("codex"))
            else:
                server._external_owner_fingerprint = "b" * 64
            return serialized

        with patch("oksoko.mcp_server.redact_data", side_effect=revoke) as serialize:
            self.call(server, "external_worker_preflight", denied=True)
            denied = self.call(server, "external_job_receipt", job_id=receipt["job_id"], denied=True)
        self.assertEqual(serialize.call_count, 2)
        self.assertNotIn(receipt["job_id"], str(denied))

    def test_all_project_read_responses_recheck_directory_after_serialization(self):
        writer, session = self.director()
        task = self.call(writer, "delegate_worker", description="Review", provider="codex", **session)
        self.call(writer, "close_session", **session)
        original = self.project.with_name("original")

        def replace_directory(data):
            serialized = redact_data(data)
            self.project.rename(original)
            self.project.mkdir()
            return serialized

        for multi in (False, True):
            client = self.client(multi_project=multi, external_workflows=True, external_owner_fingerprint="a" * 64)
            for tool in ("quota", "status", "trace", "route_explain", "read_memory", "work_list"):
                args = dict(self.path) if multi or tool in ("status", "read_memory") else {}
                if tool == "trace":
                    args.update(task_id=task["task_id"])
                with self.subTest(multi=multi, tool=tool), patch(
                    "oksoko.mcp_server.redact_data", side_effect=replace_directory,
                ) as serialize:
                    denied = self.call(client, tool, denied=True, **args)
                    serialize.assert_called_once()
                    self.assertIn("UNAUTHORIZED", str(denied))
                    self.assertNotIn(task["task_id"], str(denied))
                    self.project.rmdir()
                    original.rename(self.project)

    def test_registration_revoked_while_serializing_releases_only_the_unreturned_lease(self):
        server = self.client(read_only=False)

        def revoke(data):
            serialized = redact_data(data)
            self.engine.registry.register(FakeAdapter("claude"))
            return serialized

        with patch("oksoko.mcp_server.redact_data", side_effect=revoke) as serialize:
            denied = self.call(server, "register_session", denied=True, provider="claude", **self.path)
        serialize.assert_called_once()
        self.assertIn("UNAUTHORIZED", str(denied))
        self.assertNotIn("fencing_token", str(denied))
        self.assertFalse(server._owned_sessions)
        self.assertFalse(self.engine.store.get_lease(server._director.project_id).active)
        self.call(server, "read_memory", mode="summary", denied=True, **self.path)
        self.call(server, "register_session", provider="claude", **self.path)
        self.call(server, "read_memory", mode="summary", **self.path)
        server.serve_stdio(io.BytesIO(), io.BytesIO())

    def test_original_grants_required_for_serialized_status_checkpoint_and_cached_output(self):
        server, session = self.director()
        request = dict(session, description="Review", provider="codex", idempotency_key="cached")
        task = self.call(server, "delegate_worker", **request)

        def rotate(data):
            serialized = redact_data(data)
            self.engine.update_project_config(self.project, allowed_providers=["claude"])
            self.engine.update_project_config(self.project, allowed_providers=["claude", "codex"])
            return serialized

        for name, args in (("status", self.path), ("trace", {"task_id": task["task_id"]}), ("route_explain", {}),
                           ("checkpoint", dict(session, summary="Committed", next_step="Verify")),
                           ("delegate_worker", request)):
            with self.subTest(tool=name), patch("oksoko.mcp_server.redact_data", side_effect=rotate) as serialize:
                denied = self.call(server, name, denied=True, **args)
                serialize.assert_called_once()
                self.assertIn("UNAUTHORIZED", str(denied))
                self.assertNotIn(task["task_id"], str(denied))
                self.assertNotIn("checkpoint_id", str(denied))
        self.assertEqual(len(self.worker.calls), 1)
        self.call(server, "close_session", **session)

    def named_quota_target(self):
        # A second engine rotates the registration without touching the MCP
        # registry or project grants. No native provider is invoked.
        operator = self.engine
        root = self.project.parent.parent / "account"
        if os.name == "nt":
            get_platform().ensure_private_directory(root)
        else:
            root.mkdir(mode=0o700)
        name = "codex-blue"

        def add():
            operator.add_auth_profile(name, provider="codex", config_root=root, confirm=True)

        add()
        operator.update_project_config(self.project, allowed_providers=["claude", name])
        with patch("oksoko.core.default_registry", return_value=AdapterRegistry([FakeAdapter("claude")])):
            self.engine = OksokoEngine(paths=operator.paths)
        self.enterContext(patch.object(CodexAdapter, "probe_quota_for", return_value=self.worker.probe_quota()))

        def recreate():
            operator.remove_auth_profile(name, confirm=True)
            add()

        return name, recreate

    def test_named_quota_target_recreated_during_probe_or_before_write(self):
        name, recreate = self.named_quota_target()
        store = self.engine.store
        probe = self.engine.registry.safe_probe_quota
        save = store.save_quota_snapshot
        for boundary, registered in (("probe", True), ("write", True), ("write", False)):
            with self.subTest(boundary=boundary, registered=registered):
                server, args = self.director() if registered else (self.client(read_only=False), {})
                before = store.quota_snapshot_records().get(name)
                binding = self.engine.registration_binding(name)

                def observe(profile):
                    result = probe(profile)
                    if profile == name and boundary == "probe":
                        recreate()
                    return result

                def persist(snapshot, **kwargs):
                    if snapshot.provider == name and boundary == "write":
                        recreate()
                    return save(snapshot, **kwargs)

                with patch.object(self.engine.registry, "safe_probe_quota", side_effect=observe), \
                        patch.object(store, "save_quota_snapshot", side_effect=persist) as writes:
                    response = self.call(server, "quota", denied=True)
                self.assertIn("UNAUTHORIZED", str(response))
                self.assertNotIn(name, str(response))
                self.assertEqual(writes.call_count, 1 if boundary == "probe" else 2)
                self.assertEqual(store.quota_snapshot_records().get(name), before)
                self.assertNotEqual(self.engine.registration_binding(name), binding)
                self.assertEqual(self.call(server, "quota")["quotas"][name]["auth_profile"], name)
                if registered:
                    self.call(server, "close_session", **args)

    def test_readonly_quota_rechecks_named_target_during_response_serialization(self):
        name, recreate = self.named_quota_target()
        server = self.client()

        def redact(result):
            serialized = redact_data(result)
            recreate()
            return serialized

        with patch("oksoko.mcp_server.redact_data", side_effect=redact) as serialize:
            response = self.call(server, "quota", denied=True)
            serialize.assert_called_once()
        self.assertIn("UNAUTHORIZED", str(response))
        self.assertNotIn(name, str(response))
        self.assertEqual(self.call(server, "quota")["quotas"][name]["auth_profile"], name)
        self.assertFalse(self.engine.store.quota_snapshot_records())

    def test_readonly_quota_pins_other_targets_before_first_probe(self):
        server = self.client()
        probe = self.engine.registry.safe_probe_quota

        def replace_next(profile):
            self.engine.registry.register(FakeAdapter("codex"))
            return probe(profile)

        with patch.object(self.engine.registry, "safe_probe_quota", side_effect=replace_next) as probes:
            response = self.call(server, "quota", denied=True)
            probes.assert_called_once_with("claude")
        self.assertIn("UNAUTHORIZED", str(response))
        self.assertNotIn("codex", str(response))
        self.engine.registry.disable("codex")
        self.assertEqual(self.call(server, "quota")["quotas"]["codex"]["availability"], "offline")

    def test_quota_rechecks_local_adapter_before_commit_without_director(self):
        store = self.engine.store
        write = store._write_quota_snapshot

        def replace_after_write(tx, snapshot):
            write(tx, snapshot)
            self.engine.registry.register(FakeAdapter(snapshot.provider))

        with patch.object(store, "_write_quota_snapshot", side_effect=replace_after_write) as writer:
            with self.assertRaises(FencingTokenError):
                self.engine.refresh_quotas(["codex"])
            writer.assert_called_once()
        self.assertFalse(store.quota_snapshot_records())
        self.assertIn("codex", self.engine.refresh_quotas(["codex"]))

    def test_replacement_before_quota_history_write_discards_after_observation(self):
        server, args = self.director()
        store = self.engine.store
        finish = store.finish_quota_measurement

        def replace_before_finish(*a, **kwargs):
            self.engine.registry.register(FakeAdapter("codex"))
            return finish(*a, **kwargs)

        with patch.object(store, "finish_quota_measurement", side_effect=replace_before_finish) as writer:
            result = self.call(server, "delegate_worker", description="Review", provider="codex", **args)
            writer.assert_called_once()
        self.assertIsNotNone(writer.call_args.kwargs["after"])
        measurement, = store.list_quota_measurements(task_id=result["task_id"])
        self.assertIsNone(measurement["after"])
        self.call(server, "close_session", **args)

    def test_worker_removed_and_readded_at_launch_is_fenced(self):
        server, args = self.director()
        store = self.engine.store
        authorize = store.authorize_attempt_launch

        def replace_grant(*a, **kwargs):
            self.engine.update_project_config(self.project, allowed_providers=["claude"])
            self.engine.update_project_config(self.project, allowed_providers=["claude", "codex"])
            return authorize(*a, **kwargs)

        with patch.object(store, "authorize_attempt_launch", side_effect=replace_grant) as gate:
            self.call(server, "delegate_worker", denied=True, description="Review", provider="codex", **args)
            gate.assert_called_once()
        task, = store.list_tasks()
        self.assertEqual(store.count_attempts(task.task_id), 0)
        self.assertNotEqual(store.get_session(task.session_id).status, "active")
        self.call(server, "close_session", **args)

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

    def test_lease_released_during_fresh_evidence_collection_withholds_output(self):
        server, session = self.director()
        evidence = server._project_evidence
        self.worker.enqueue(FakeScriptStep(stdout="Private fresh response"))

        def release(*args):
            result = evidence(*args)
            self.engine.store.release_session(session["session_id"])
            return result

        with patch.object(server, "_project_evidence", side_effect=release) as collect:
            denied = self.call(server, "delegate_worker", denied=True, description="Review", provider="codex",
                               **session)
        collect.assert_called_once()
        self.assertIn("UNAUTHORIZED", str(denied))
        self.assertNotIn("Private fresh response", str(denied))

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
