"""Offline MCP memory sync, lifecycle and retrieval contracts."""

from __future__ import annotations

import hashlib
import io
import json
import os
import sqlite3
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, nullcontext
from pathlib import Path
from unittest.mock import patch

from oksoko.adapters.fake import FakeAdapter
from oksoko.adapters.registry import AdapterRegistry
from oksoko.config import GlobalConfig, resolve_paths
from oksoko.core import OksokoEngine
from oksoko.mcp_server import OksokoMCPServer
from oksoko.memory import MemoryConflictError, STATE_END, STATE_START
from oksoko.memory_projection import (
    MAX_ENTRY_BYTES, MAX_SYNC_ENTRIES, REFERENCE_PREFIX, live_decisions, priority_kind, record_revision,
)
from oksoko.memory_sync import AUTO_FULL_MAX_CHARS, EXCERPT_CHARS, MAX_ITEMS, MAX_PROJECTS, TTL_SECONDS, _excerpt
from oksoko.models import WorkspaceType
from oksoko.platform import get_platform
from oksoko.security import redact_data


class MemorySyncTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.path = self.root / "project"
        self.path.mkdir()
        self.notes = self.path / "devam.md"
        self.engine = OksokoEngine(
            paths=resolve_paths(self.root / "home"),
            registry=AdapterRegistry([FakeAdapter("first"), FakeAdapter("second")]),
            config=GlobalConfig(allowed_providers=["first", "second"]),
        )
        self.project = self.engine.init_project(self.path)
        self.server = self.client()

    def client(self, engine=None, **options):
        if not options.get("multi_project"):
            options.setdefault("bound_project_path", self.path)
        server = OksokoMCPServer(engine or self.engine, **options)
        server.handle_message({"jsonrpc": "2.0", "id": 1, "method": "initialize"})
        return server

    def call(self, server=None, *, name="oksoko_read_memory", denied=False, **args):
        args.setdefault("project_path", str(self.path))
        result = (server or self.server).handle_message({
            "jsonrpc": "2.0", "id": 2, "method": "tools/call",
            "params": {"name": name, "arguments": args},
        })
        if denied:
            self.assertTrue("error" in result or result["result"]["isError"], result)
            return result
        self.assertNotIn("error", result)
        self.assertFalse(result["result"]["isError"], result)
        return json.loads(result["result"]["content"][0]["text"])

    def delta(self, previous, server=None, **args):
        args.setdefault("context_retained", True)
        return self.call(server, mode="delta", cursor=previous["cursor"], **args)

    def save(self, key, value, **args):
        return self.engine.set_memory("workspace", key, value, project_path=self.path, **args)

    def delete(self, key):
        self.engine.delete_memory("workspace", key, project_path=self.path, confirm=True)

    def register(self, server, provider):
        session = self.call(server, name="oksoko_register_session", provider=provider)
        return {k: session[k] for k in ("session_id", "fencing_token")}

    def assert_revoked_writes(self, server, session):
        store = server.engine.store
        project_id = self.project.project_id
        before = store.list_memory_checkpoints(project_id)
        events = store.list_events(project_id=project_id, event_type="checkpoint.saved")
        with (patch.object(server.engine, "_build_checkpoint") as build,
              patch.object(server.engine, "delegate_subtask") as delegate):
            for tool, args in (("oksoko_checkpoint", dict(summary="Revoked", next_step="Do not publish")),
                               ("oksoko_delegate_worker", dict(description="Do not dispatch"))):
                result = self.call(server, name=tool, denied=True, **session, **args)
                self.assertIn("UNAUTHORIZED", str(result))
            build.assert_not_called()
            delegate.assert_not_called()
        self.assertEqual(store.list_memory_checkpoints(project_id), before)
        self.assertEqual(store.list_events(project_id=project_id, event_type="checkpoint.saved"), events)
        self.assertTrue(store.get_lease(project_id).active)

    def named_session(self):
        # Separate operator and MCP engines to exercise disk-backed refresh.
        root = self.root / "account"
        if os.name == "nt":
            get_platform().ensure_private_directory(root)
        else:
            root.mkdir(mode=0o700)
        self.engine.add_auth_profile("codex-blue", provider="codex", config_root=root, confirm=True)
        self.engine.update_project_config(self.path, allowed_providers=["codex-blue"])
        with patch("oksoko.core.default_registry", return_value=AdapterRegistry()):
            reader = OksokoEngine(paths=self.engine.paths)
        fake = FakeAdapter("codex-blue")
        self.enterContext(patch.object(reader.registry, "safe_discover", return_value=fake.discover()))
        self.enterContext(patch.object(reader.registry, "safe_probe_quota", return_value=fake.probe_quota()))
        server = self.client(reader, read_only=False)
        return server, self.register(server, "codex-blue"), root

    def publish_decisions(self, decisions):
        server = self.client(read_only=False)
        session = self.register(server, "first")
        self.call(server, name="oksoko_checkpoint", summary="State", next_step="Continue",
                  decisions=decisions, **session)
        self.call(server, name="oksoko_close_session", **session)

    def test_legacy_read_shape_and_strict_opt_in_schema(self):
        text = "Başlangıç.\n" + "z" * 11000 + " tail\n"
        self.notes.write_text(text, encoding="utf-8")
        expected = {"project_id": self.project.project_id, "devam_md": text,
                    "sha256": hashlib.sha256(text.encode()).hexdigest()}
        self.assertEqual(self.call(), expected)
        self.assertEqual(self.call(mode="full"), expected)
        for bad in ({"mode": "history"}, {"context_retained": True}, {"mode": "search"},
                    {"mode": "search", "query": " "}, {"mode": "search", "query": "x" * 513},
                    {"mode": "delta", "cursor": "y" * 129}, {"mode": "summary", "query": "text"},
                    {"mode": "delta", "context_retained": 1}, {"mode": "summary", "include_personal": True},
                    {"mode": "summary", "owner": "self"}, {"mode": "delta", "agent": "first"}):
            with self.subTest(bad=bad):
                self.assertEqual(self.call(denied=True, **bad)["error"]["code"], -32602)

    def test_returning_session_unchanged_and_incremental_replacement(self):
        self.notes.write_text("Context for this project only", encoding="utf-8")
        before = self.save("open:one", "Review release")
        self.save("obsolete-private-label", "Discard private marker")
        first = self.call(mode="summary")
        self.assertRegex(first["cursor"], r"^[0-9a-f]{64}$")
        self.assertNotIn("private", repr(self.server._memory_sync._projects))
        old = next(item for item in first["items"] if item["source"].endswith("private-label"))
        unchanged = self.delta(first)
        self.assertEqual(unchanged["mode"], "unchanged")
        self.assertLess(len(json.dumps(unchanged)), 240)
        self.assertNotIn("Review release", str(unchanged))
        self.save("open:one", "Review migration", expected_version=before["version"])
        self.save("risk:two", "Do not rerun a charge")
        self.delete("obsolete-private-label")
        delta = self.delta(unchanged)
        self.assertEqual(delta["mode"], "delta")
        self.assertEqual([item["text"] for item in delta["added"]], ["Do not rerun a charge"])
        self.assertEqual([item["text"] for item in delta["changed"]], ["Review migration"])
        self.assertEqual(delta["deleted"], [old["key"]])
        for obsolete in ("private-label", "private marker", "Review release", "Context for this project"):
            self.assertNotIn(obsolete, str(delta))
        self.assertEqual(self.delta(delta)["mode"], "unchanged")
        self.assertTrue(self.delta(first)["reset"])

    def test_new_director_same_connection_gets_current_summary(self):
        client = self.client(read_only=False)
        first = self.register(client, "first")
        self.call(client, name="oksoko_checkpoint", summary="Current state", pending_items=["Run checks"],
                  open_issues=["Production risk"], next_step="Verify first", **first)
        initial = self.call(client, mode="summary")
        self.assertEqual(self.delta(initial, client)["mode"], "unchanged")
        self.call(client, name="oksoko_close_session", **first)
        second = self.register(client, "second")
        fresh = self.delta(initial, client)
        self.assertEqual(fresh["mode"], "summary")
        self.assertTrue(fresh["reset"])
        for required in ("Current state", "Run checks", "Production risk", "Verify first"):
            self.assertIn(required, str(fresh))
        self.call(client, name="oksoko_checkpoint", summary="Updated", next_step="Done", **second)
        change = self.delta(fresh, client)
        old = {item["key"] for item in fresh["items"] if item["text"] in ("Run checks", "Production risk")}
        self.assertEqual(set(change["deleted"]), old)
        self.assertNotIn("Production risk", str(change))
        self.assertEqual(self.engine.search_memory("Production risk", project_path=self.path), [])
        self.assertEqual(len(self.engine.store.list_memory_checkpoints(self.project.project_id)), 2)
        self.call(client, name="oksoko_close_session", **second)

    def test_closed_director_cannot_become_a_local_reader_or_borrow_another_lease(self):
        self.save("pin:private", "private lease marker")
        server = self.client(read_only=False)
        first = self.register(server, "first")
        baseline = self.call(server, mode="summary")
        self.call(server, name="oksoko_close_session", **first)

        def assert_closed():
            with patch.object(server._memory_sync, "read") as read:
                for args in ({}, {"mode": "full"}, {"mode": "summary"}, {"mode": "search", "query": "marker"},
                             {"mode": "delta", "cursor": baseline["cursor"], "context_retained": True}):
                    denied = self.call(server, denied=True, **args)
                    self.assertIn("UNAUTHORIZED", str(denied))
                    self.assertNotIn("private lease marker", str(denied))
                read.assert_not_called()

        assert_closed()
        server.handle_message({"jsonrpc": "2.0", "id": 3, "method": "initialize"})
        other = self.client(read_only=False)
        borrowed = self.register(other, "first")
        assert_closed()
        self.assertIn("private lease marker", str(self.call(mode="summary")))
        self.call(other, name="oksoko_close_session", **borrowed)
        replacement = self.register(server, "first")
        fresh = self.delta(baseline, server)
        self.assertTrue(fresh["reset"])
        self.assertIn("private lease marker", str(fresh))
        self.assertGreater(replacement["fencing_token"], first["fencing_token"])
        server.serve_stdio(io.BytesIO(), io.BytesIO())
        server.handle_message({"jsonrpc": "2.0", "id": 4, "method": "initialize"})
        assert_closed()

    def test_reinitialization_during_project_lookup_stops_memory_before_read(self):
        server = self.client()
        lookup = server._bound_project

        def initialize(path):
            project = lookup(path)
            server.handle_message({"jsonrpc": "2.0", "id": 3, "method": "initialize"})
            return project

        with (patch.object(server, "_bound_project", side_effect=initialize),
              patch("oksoko.mcp_server.MemorySync.read") as read):
            denied = self.call(server, mode="summary", denied=True)
            read.assert_not_called()
        self.assertIn("UNAUTHORIZED", str(denied))
        self.call(server, mode="summary")

    def test_new_registration_cannot_authorize_an_inflight_memory_read(self):
        self.save("pin:private", "private old response")
        server = self.client(read_only=False)
        first = self.register(server, "first")
        read = server._memory_sync.read
        replacement = {}

        def register_again(*args, **kwargs):
            result = read(*args, **kwargs)
            self.call(server, name="oksoko_close_session", **first)
            replacement.update(self.register(server, "first"))
            return result

        with patch.object(server._memory_sync, "read", side_effect=register_again):
            denied = self.call(server, mode="summary", denied=True)
        self.assertIn("UNAUTHORIZED", str(denied))
        self.assertNotIn("private old response", str(denied))
        self.assertIn("private old response", str(self.call(server, mode="summary")))
        self.call(server, name="oksoko_close_session", **replacement)

    def test_memory_serialization_rechecks_original_lease_grants_profile_and_connection(self):
        note = self.save("pin:private", "private serialization marker")
        self.notes.write_text("private serialization marker", encoding="utf-8")
        server = self.client(read_only=False)
        for boundary, mode in (("release", "full"), ("grant", "summary"), ("profile", "search"),
                               ("initialize", "delta")):
            with self.subTest(boundary=boundary):
                session = self.register(server, "first")
                baseline = self.call(server, mode="summary")
                args = {"mode": mode}
                if mode == "search":
                    args["query"] = "marker"
                if mode == "delta":
                    args.update(cursor=baseline["cursor"], context_retained=True)
                    self.save("pin:private", "changed private serialization marker", expected_version=note["version"])

                def revoke(data):
                    encoded = redact_data(data)
                    if boundary == "release":
                        self.engine.store.release_session(session["session_id"])
                    elif boundary == "grant":
                        self.engine.update_project_config(self.path, allowed_providers=["second"])
                        self.engine.update_project_config(self.path, allowed_providers=["first", "second"])
                    elif boundary == "profile":
                        self.engine.registry.register(FakeAdapter("first"))
                    else:
                        server.handle_message({"jsonrpc": "2.0", "id": 4, "method": "initialize"})
                    return encoded

                with patch("oksoko.mcp_server.redact_data", side_effect=revoke) as serialize:
                    denied = self.call(server, denied=True, **args)
                serialize.assert_called_once()
                self.assertIn("UNAUTHORIZED", str(denied))
                self.assertNotIn("private serialization marker", str(denied))
                if boundary != "release":
                    self.call(server, name="oksoko_close_session", **session)

    def test_notes_changed_during_serialization_withhold_all_modes_and_keep_cursor(self):
        for mode in ("full", "summary", "delta", "search"):
            with self.subTest(mode=mode):
                self.notes.write_text("original", encoding="utf-8")
                baseline = self.call(mode="summary")
                self.notes.write_text("withdrawn marker", encoding="utf-8")
                args = {"mode": mode}
                if mode == "search":
                    args["query"] = "marker"
                if mode == "delta":
                    args.update(cursor=baseline["cursor"], context_retained=True)

                def withdraw(data):
                    encoded = redact_data(data)
                    self.assertIn("withdrawn marker", str(encoded))
                    if mode in ("full", "delta"):
                        self.notes.unlink()
                    else:
                        self.notes.write_text("replacement", encoding="utf-8")
                    return encoded

                with patch("oksoko.mcp_server.redact_data", side_effect=withdraw):
                    denied = self.call(denied=True, **args)
                self.assertIn("UNAUTHORIZED", str(denied))
                self.assertNotIn("withdrawn marker", str(denied))
                self.assertNotIn("withdrawn marker", repr(self.server._memory_sync._projects))
                retry = self.delta(baseline)
                self.assertEqual(retry["mode"], "delta")
                self.assertTrue(retry["changed"] if self.notes.exists() else retry["deleted"])

    def test_full_binds_the_actual_read_even_if_notes_are_immediately_restored(self):
        self.notes.write_text("stable", encoding="utf-8")
        read_notes = self.engine.memory.read_notes

        def transient(root):
            if read.call_count == 1:
                return "transient marker"
            return read_notes(root)

        with patch.object(self.engine.memory, "read_notes", side_effect=transient) as read:
            denied = self.call(mode="full", denied=True)
        self.assertIn("UNAUTHORIZED", str(denied))
        self.assertNotIn("transient marker", str(denied))

    def test_stdio_notes_removed_after_frame_encoding_preserve_cursor(self):
        self.notes.write_text("original", encoding="utf-8")
        baseline = self.call(mode="summary")
        self.notes.write_text("wire marker", encoding="utf-8")
        args = dict(mode="delta", cursor=baseline["cursor"], context_retained=True, project_path=str(self.path))
        encode = json.dumps
        wire = "".join(encode({"jsonrpc": "2.0", "id": number, "method": "tools/call",
                               "params": {"name": "oksoko_read_memory", "arguments": args}}) + "\n"
                       for number in (1, 2))

        def serialize(data, **kwargs):
            encoded = encode(data, **kwargs)
            if isinstance(data, dict) and data.get("id") == 1 and "jsonrpc" in data and "wire marker" in encoded:
                self.notes.unlink()
            return encoded

        out = io.BytesIO()
        with patch("oksoko.mcp_server.json.dumps", side_effect=serialize):
            self.server.serve_stdio(io.BytesIO(wire.encode()), out)
        self.assertFalse(self.notes.exists())
        self.assertNotIn(b"wire marker", out.getvalue())
        denied, retry = map(json.loads, out.getvalue().splitlines())
        self.assertTrue(denied["result"]["isError"])
        delta = json.loads(retry["result"]["content"][0]["text"])
        self.assertEqual(delta["mode"], "delta")
        self.assertTrue(delta["deleted"])

    def test_removed_or_revised_entries_withhold_reply_and_preserve_delivered_cursor(self):
        for mode in ("summary", "search", "delta"):
            with self.subTest(mode=mode):
                key = "pin:" + mode
                original = self.save(key, "initial value")
                baseline = self.call(mode="summary")
                changed = self.save(key, "private marker", expected_version=original["version"])
                args = {"mode": mode}
                if mode == "search":
                    args.update(query="marker", include_stale=True)
                if mode == "delta":
                    args.update(cursor=baseline["cursor"], context_retained=True)

                def remove(data):
                    encoded = redact_data(data)
                    if mode == "search":
                        self.save(key, "replacement", expected_version=changed["version"])
                    else:
                        self.delete(key)
                    return encoded

                with patch("oksoko.mcp_server.redact_data", side_effect=remove) as serialize:
                    denied = self.call(denied=True, **args)
                self.assertIn("private marker", str(serialize.call_args))
                self.assertIn("UNAUTHORIZED", str(denied))
                self.assertNotIn("private marker", str(denied))
                retry = self.delta(baseline)
                self.assertEqual(retry["mode"], "delta")
                self.assertTrue(retry["changed"] if mode == "search" else retry["deleted"])

    def test_stdio_revocation_after_encoding_withholds_reference_and_preserves_cursor(self):
        entry = self.save("decision:wire-private", "withdrawn text")
        self.publish_decisions(self.engine._owner_rationale_decisions(self.project))
        baseline = self.call(mode="summary")
        self.save("new", "private delta marker")
        encode = json.dumps
        revoked = []

        def serialize(data, **kwargs):
            encoded = encode(data, **kwargs)
            if not isinstance(data, dict) or "jsonrpc" not in data or data["result"]["isError"]:
                return encoded
            if data["id"] == 1:
                revoked.append("wire-private" in encoded)
                self.engine.reject_memory_decision(entry["id"], "withdrawn", project_path=self.path,
                                                   expected_version=entry["version"])
            if data["id"] == 2:
                revoked.append("private delta marker" in encoded)
                self.delete("new")
            return encoded

        def request(number, **args):
            return encode({"jsonrpc": "2.0", "id": number, "method": "tools/call",
                           "params": {"name": "oksoko_read_memory",
                                      "arguments": {"project_path": str(self.path), **args}}}) + "\n"

        delta = dict(mode="delta", cursor=baseline["cursor"], context_retained=True)
        wire = request(1, mode="full") + request(2, **delta) + request(3, **delta)
        out = io.BytesIO()
        with patch("oksoko.mcp_server.json.dumps", side_effect=serialize):
            self.server.serve_stdio(io.BytesIO(wire.encode()), out)
        self.assertEqual(revoked, [True, True])
        self.assertNotIn(b"wire-private", out.getvalue())
        self.assertNotIn(b"private delta marker", out.getvalue())
        denied, removed, retry = map(json.loads, out.getvalue().splitlines())
        self.assertTrue(denied["result"]["isError"])
        self.assertTrue(removed["result"]["isError"])
        self.assertEqual(json.loads(retry["result"]["content"][0]["text"])["mode"], "delta")

    def test_read_only_multi_project_watches_absent_memory_without_creating_it(self):
        reader = OksokoEngine(paths=self.engine.paths, read_only=True, registry=self.engine.registry,
                              config=self.engine.config)
        server = self.client(reader, multi_project=True)
        baseline = self.call(server, mode="summary")
        self.assertFalse(reader._private_memory.path.exists())
        read = reader.memory.read_notes
        created = []

        def create_during_read(root):
            notes = read(root)
            if not created:
                self.save("pin:new", "newly committed")
                created.append(True)
            return notes

        # Arm only once the direct response has been rendered.
        def serialize(data):
            self.enterContext(patch.object(reader.memory, "read_notes", side_effect=create_during_read))
            return redact_data(data)

        with patch("oksoko.mcp_server.redact_data", side_effect=serialize):
            denied = self.call(server, mode="summary", denied=True)
        self.assertIn("UNAUTHORIZED", str(denied))
        self.assertTrue(created)
        self.assertIn("newly committed", str(self.delta(baseline, server)))

    def test_final_notes_read_cannot_publish_deleted_memory_or_lost_lease(self):
        for stdio in (False, True):
            for change in ("delete", "release"):
                with self.subTest(stdio=stdio, change=change):
                    server = self.client(read_only=False)
                    session = self.register(server, "first")
                    baseline = self.call(server, mode="summary")
                    sync = server._memory_sync
                    previous = sync._projects
                    key = f"pin:{stdio}-{change}"
                    self.save(key, "private pending text")
                    args = dict(mode="delta", cursor=baseline["cursor"], context_retained=True,
                                project_path=str(self.path))
                    wire = json.dumps({"jsonrpc": "2.0", "id": 2, "method": "tools/call",
                                       "params": {"name": "oksoko_read_memory", "arguments": args}})
                    encode = json.dumps
                    read = self.engine.memory.read_notes
                    armed = False
                    changed = []

                    def serialize(data, **kwargs):
                        nonlocal armed
                        encoded = encode(data, **kwargs)
                        if "private pending text" in encoded and isinstance(data, dict):
                            if (stdio and "jsonrpc" in data) or (not stdio and kwargs.get("indent") == 2):
                                armed = True
                        return encoded

                    def during_notes(root):
                        notes = read(root)
                        if armed and not changed:
                            if change == "release":
                                self.engine.store.release_session(session["session_id"])
                            else:
                                self.delete(key)
                            changed.append(change)
                        return notes

                    with patch("oksoko.mcp_server.json.dumps", side_effect=serialize), patch.object(
                        self.engine.memory, "read_notes", side_effect=during_notes
                    ):
                        if stdio:
                            out = io.BytesIO()
                            server.serve_stdio(io.BytesIO((wire + "\n").encode()), out)
                            denied = json.loads(out.getvalue())
                        else:
                            denied = self.call(server, denied=True, **args)
                    self.assertEqual(changed, [change])
                    self.assertTrue(denied["result"]["isError"])
                    self.assertNotIn("private pending text", str(denied))
                    self.assertIs(sync._projects, previous)
                    if change == "release":
                        self.delete(key)
                    elif not stdio:
                        self.assertEqual(self.delta(baseline, server)["mode"], "unchanged")
                        self.call(server, name="oksoko_close_session", **session)

    def test_concurrent_wal_commit_during_final_admission_invalidates_snapshot(self):
        self.save("pin:pending", "private pending text")
        server = self.client(multi_project=True)
        verify = self.engine.store.verify_admission
        encode = json.dumps
        armed = False
        committed = []

        def serialize(data, **kwargs):
            nonlocal armed
            encoded = encode(data, **kwargs)
            if kwargs.get("indent") == 2 and "private pending text" in encoded:
                armed = True
            return encoded

        def admission(*args, **kwargs):
            project = verify(*args, **kwargs)
            if armed and not committed:
                pool.submit(self.delete, "pin:pending").result(timeout=5)
                committed.append(True)
            return project

        # Keep WAL open so a main-file timestamp check alone cannot see the deletion.
        with self.engine._private_memory._database(), ThreadPoolExecutor(max_workers=1) as pool, patch(
            "oksoko.mcp_server.json.dumps", side_effect=serialize
        ), patch.object(self.engine.store, "verify_admission", side_effect=admission):
            denied = self.call(server, mode="summary", denied=True)
        self.assertEqual(committed, [True])
        self.assertIn("UNAUTHORIZED", str(denied))
        self.assertNotIn("private pending text", str(denied))
        self.assertFalse(server._memory_sync._projects)

    def test_lease_released_during_outer_frame_encoding_withholds_memory(self):
        self.save("pin:private", "private wire marker")
        for framed, req_id in ((False, None), (True, 42)):
            with self.subTest(framed=framed):
                server = self.client(read_only=False)
                session = self.register(server, "first")
                request = json.dumps({
                    "jsonrpc": "2.0", "method": "tools/call", "id": req_id,
                    "params": {"name": "oksoko_read_memory",
                               "arguments": {"project_path": str(self.path), "mode": "summary"}},
                }).encode()
                wire = (f"Content-Length: {len(request)}\r\n\r\n".encode() + request if framed else request + b"\n")
                encode = json.dumps
                released = []

                def serialize(data, **kwargs):
                    encoded = encode(data, **kwargs)
                    if isinstance(data, dict) and "jsonrpc" in data and "private wire marker" in encoded:
                        self.engine.store.release_session(session["session_id"])
                        released.append(True)
                    return encoded

                out = io.BytesIO()
                with patch("oksoko.mcp_server.json.dumps", side_effect=serialize):
                    server.serve_stdio(io.BytesIO(wire), out)
                self.assertEqual(released, [True])
                body = out.getvalue()
                self.assertNotIn(b"private wire marker", body)
                if framed:
                    header, body = body.split(b"\r\n\r\n")
                    self.assertEqual(header, f"Content-Length: {len(body)}".encode())
                reply = json.loads(body)
                self.assertEqual(reply["id"], req_id)
                self.assertTrue(reply["result"]["isError"])

    def test_missing_version_context_compaction_expiration_and_reinitialization(self):
        self.save("pin:target", "Keep this")
        for flags in ({}, {"context_retained": False}, {"context_retained": True, "context_compacted": True},
                      {"context_retained": True, "cursor": "invalid"}, {"context_retained": True, "cursor": ""},
                      {"context_retained": True, "include_stale": True}):
            summary = self.call(mode="summary")
            self.assertEqual(self.call(mode="delta", **flags, **(
                {} if "cursor" in flags else {"cursor": summary["cursor"]}
            ))["mode"], "summary")
        self.assertTrue(self.call(mode="delta", context_retained=True)["reset"])
        summary = self.call(mode="summary")
        self.assertTrue(self.delta(summary, self.client())["reset"])
        self.server.serve_stdio(io.BytesIO(), io.BytesIO())
        self.assertTrue(self.delta(summary)["reset"])
        summary = self.call(mode="summary")
        self.server.handle_message({"jsonrpc": "2.0", "id": 1, "method": "initialize"})
        self.assertTrue(self.delta(summary)["reset"])
        summary = self.call(mode="summary")
        self.server._memory_sync._projects[self.project.project_id].seen -= TTL_SECONDS + 1
        refreshed = self.delta(summary)
        self.assertTrue(refreshed["reset"])
        self.assertIn("Keep this", str(refreshed))

    def test_scope_isolation_worker_controls_and_revoked_project(self):
        client = self.client(multi_project=True)
        self.save("private", "alpha only")
        self.engine.set_memory("personal", "global", "personal only")
        self.notes.write_text("Alpha human notes", encoding="utf-8")
        summary = self.call(client, mode="summary")
        self.assertNotIn("personal only", str(summary))
        self.assertFalse(self.call(mode="search", query="personal")["results"])
        self.assertNotIn("alpha only", str(self.call(self.client(external_worker="first"), mode="summary")))
        other = self.root / "other"
        other.mkdir()
        self.engine.init_project(other, workspace_type=WorkspaceType.RESEARCH)
        (other / "devam.md").write_text("wrong type", encoding="utf-8")
        self.engine.set_memory("workspace", "private", "beta only", project_path=other)
        self.call(mode="summary", project_path=str(other), denied=True)
        switched = self.delta(summary, client, project_path=str(other))
        self.assertEqual(switched["mode"], "summary")
        self.assertIn("beta only", str(switched))
        for phrase in ("alpha only", "wrong type", "Alpha human notes", "personal only"):
            self.assertNotIn(phrase, str(switched))
        with patch.dict(os.environ, {"OKSOKO_MANAGED_ROLE": "worker"}):
            self.call(client, mode="summary", denied=True)
            self.call(client, mode="delta", cursor=summary["cursor"], context_retained=True, denied=True)
        self.engine.forget_project(self.path, confirm=True)
        response = self.call(client, mode="delta", cursor=summary["cursor"], context_retained=True, denied=True)
        self.assertNotIn("alpha only", str(response))

    def test_owner_and_permission_change_invalidate_the_cursor(self):
        server = self.client(external_workflows=True, external_owner_fingerprint="a" * 64)
        self.save("private", "local owner only")
        previous = self.call(server, mode="summary")
        self.assertNotIn("local owner only", str(previous))
        server._external_owner_fingerprint = "b" * 64
        new = self.delta(previous, server)
        self.assertTrue(new["reset"])
        self.engine.update_project_config(self.path, allowed_providers=["second"])
        self.assertTrue(self.delta(new, server)["reset"])

    def test_revoked_live_director_cannot_continue_with_a_cached_cursor(self):
        server = self.client(read_only=False)
        session = self.register(server, "first")
        self.save("decision:access", "hidden after revocation")
        initial = self.call(server, mode="summary")
        self.assertIn("hidden after revocation", str(initial))
        self.engine.update_project_config(self.path, allowed_providers=["second"])
        self.assert_revoked_writes(server, session)
        for options in ({"mode": "delta", "cursor": initial["cursor"], "context_retained": True},
                        {"mode": "summary"}, {"mode": "search", "query": "hidden"}):
            self.assertNotIn("hidden after revocation", str(self.call(server, denied=True, **options)))
        self.call(server, name="oksoko_close_session", **session)

    def test_removed_profile_cannot_read_any_mode_or_downgrade_to_an_unbound_reader(self):
        server, session, _ = self.named_session()
        self.save("pin:private", "restricted workspace")
        initial = self.call(server, mode="summary")
        self.assertIn("restricted workspace", str(initial))
        self.engine.remove_auth_profile("codex-blue", confirm=True)
        self.assert_revoked_writes(server, session)
        with patch.object(server._memory_sync, "read") as read:
            for options in ({}, {"mode": "full"}, {"mode": "summary"}, {"mode": "search", "query": "restricted"},
                            {"mode": "delta", "cursor": initial["cursor"], "context_retained": True}):
                with self.subTest(options=options):
                    result = self.call(server, denied=True, **options)
                    self.assertIn("UNAUTHORIZED", str(result))
                    self.assertNotIn("restricted workspace", str(result))
            self.call(server, name="oksoko_close_session", **session)
            server.handle_message({"jsonrpc": "2.0", "id": 3, "method": "initialize"})
            self.call(server, mode="summary", denied=True)
            read.assert_not_called()

    def test_identical_profile_recreated_between_reads_requires_a_new_session(self):
        server, session, root = self.named_session()
        self.save("pin:private", "restricted workspace")
        initial = self.call(server, mode="summary")
        self.engine.remove_auth_profile("codex-blue", confirm=True)
        self.engine.add_auth_profile("codex-blue", provider="codex", config_root=root, confirm=True)
        self.assert_revoked_writes(server, session)
        self.call(server, mode="summary", denied=True)
        self.call(server, mode="delta", cursor=initial["cursor"], context_retained=True, denied=True)
        self.call(server, name="oksoko_close_session", **session)
        replacement = self.register(server, "codex-blue")
        fresh = self.delta(initial, server)
        self.assertTrue(fresh["reset"])
        self.assertIn("restricted workspace", str(fresh))
        self.call(server, name="oksoko_checkpoint", summary="New session", next_step="Continue", **replacement)
        self.call(server, name="oksoko_close_session", **replacement)

    def test_revocation_during_read_discards_the_response(self):
        server, session, _ = self.named_session()
        self.save("pin:private", "restricted workspace")
        read = server._memory_sync.read

        def revoke(*args, **kwargs):
            result = read(*args, **kwargs)
            self.engine.remove_auth_profile("codex-blue", confirm=True)
            return result

        with patch.object(server._memory_sync, "read", side_effect=revoke):
            result = self.call(server, mode="summary", denied=True)
            self.assertIn("UNAUTHORIZED", str(result))
            self.assertNotIn("restricted workspace", str(result))
        self.call(server, name="oksoko_close_session", **session)

    def test_disabled_director_cannot_read_memory(self):
        server = self.client(read_only=False)
        session = self.register(server, "first")
        self.engine.registry.disable("first")
        self.assert_revoked_writes(server, session)
        self.call(server, mode="summary", denied=True)
        self.call(server, name="oksoko_close_session", **session)

    def test_profile_recreated_at_checkpoint_save_cannot_replace_latest_memory(self):
        server, session, root = self.named_session()
        args = dict(name="oksoko_checkpoint", next_step="Continue", **session)
        first = self.call(server, summary="Authorized state", **args)
        store = server.engine.store
        save = store.save_checkpoint

        def replace_before_writer(*args, **kwargs):
            self.engine.remove_auth_profile("codex-blue", confirm=True)
            self.engine.add_auth_profile("codex-blue", provider="codex", config_root=root, confirm=True)
            return save(*args, **kwargs)

        with patch.object(store, "save_checkpoint", side_effect=replace_before_writer) as writer:
            response = self.call(server, denied=True, summary="Revoked state", **args)
            writer.assert_called_once()
        self.assertIn("UNAUTHORIZED", str(response))
        latest, = store.list_memory_checkpoints(self.project.project_id)
        self.assertEqual(latest.checkpoint_id, first["checkpoint_id"])
        self.assertEqual(len(store.list_events(event_type="checkpoint.saved")), 1)
        self.assertNotIn("Revoked state", str(self.call()))
        self.call(server, name="oksoko_close_session", **session)

    def test_allowlist_loss_during_checkpoint_preparation_prevents_publication(self):
        server = self.client(read_only=False)
        session = self.register(server, "first")
        build = self.engine._build_checkpoint

        def revoke_after_build(**kwargs):
            checkpoint = build(**kwargs)
            self.engine.update_project_config(self.path, allowed_providers=["second"])
            return checkpoint

        with patch.object(self.engine, "_build_checkpoint", side_effect=revoke_after_build) as prepare:
            response = self.call(server, name="oksoko_checkpoint", denied=True, summary="Revoked",
                                 next_step="Stop", **session)
            prepare.assert_called_once()
        self.assertIn("UNAUTHORIZED", str(response))
        self.assertIsNone(self.engine.store.get_latest_checkpoint(self.project.project_id))
        self.assertFalse(self.engine.store.list_events(event_type="checkpoint.saved"))
        server.serve_stdio(io.BytesIO(), io.BytesIO())
        self.assertFalse(self.engine.store.get_lease(self.project.project_id).active)

    def test_local_disable_before_checkpoint_commit_rolls_back_record_and_event(self):
        server = self.client(read_only=False)
        session = self.register(server, "first")
        store = self.engine.store
        insert = store._insert_checkpoint_tx

        def disable_after_insert(*args, **kwargs):
            insert(*args, **kwargs)
            self.engine.registry.disable("first")

        with patch.object(store, "_insert_checkpoint_tx", side_effect=disable_after_insert) as write:
            response = self.call(server, name="oksoko_checkpoint", denied=True, summary="Revoked",
                                 next_step="Stop", **session)
            write.assert_called_once()
        self.assertIn("UNAUTHORIZED", str(response))
        self.assertIsNone(store.get_latest_checkpoint(self.project.project_id))
        self.assertFalse(store.list_events(event_type="checkpoint.saved"))
        self.call(server, name="oksoko_close_session", **session)

    def test_large_single_line_edits_are_small_and_exact_after_redaction(self):
        original = "ş🚦" * 2750 + "a" * 5500
        self.assertEqual(len(original), 11000)
        self.notes.write_text(original, encoding="utf-8")
        previous = self.call(mode="summary")
        self.assertTrue(previous["truncated"])
        for offset, count, inserted in ((5500, 1, "marker"), (3, 0, "Y"), (10996, 4, ""), (0, 1, "")):
            updated = original[:offset] + inserted + original[offset + count:]
            self.notes.write_text(updated, encoding="utf-8")
            delta = self.delta(previous)
            item, = delta["changed"]
            edit = item["edit"]
            self.assertLessEqual(len(edit["insert"]), 128 + len(inserted))
            start = edit["start"]
            self.assertEqual(original[:start] + edit["insert"] + original[start + edit["delete"]:], updated)
            self.assertLess(len(json.dumps(delta, ensure_ascii=False)), 1400)
            original, previous = updated, delta
        note = self.save("owner-line", "b" * 11000)
        snapshot = self.call(mode="summary")
        self.save("owner-line", "b" * 5450 + " highlight " + "b" * 5550, expected_version=note["version"])
        self.assertIn("highlight", self.delta(snapshot)["changed"][0]["edit"]["insert"])

    def test_history_and_inactive_versions_never_replay_in_sync_or_search(self):
        entry = self.save("decision:periwinkle", "old-lilac")
        current = self.save(entry["id"], "blueberry", expected_version=entry["version"])
        with self.assertRaises(MemoryConflictError):
            self.save(entry["id"], "lost update", expected_version=entry["version"])
        history, = self.engine.decision_history(project_path=self.path)
        self.assertEqual([row["value"] for row in history["revisions"]], ["old-lilac"])
        first = self.call(mode="summary")
        ref = REFERENCE_PREFIX + f"workspace:{entry['id']} (version {current['version'][:12]})"
        self.publish_decisions([ref])
        self.assertIn("periwinkle", str(self.call()))
        self.notes.write_text(f"human\n{STATE_START}\nlegacyblue\n{STATE_END}\n", encoding="utf-8")
        before = self.call(mode="summary")
        self.engine.reject_memory_decision(entry["id"], "withdrawn", project_path=self.path,
                                           expected_version=current["version"])
        change = self.delta(before)
        self.assertIn(first["items"][0]["key"], change["deleted"])
        for term in ("periwinkle", "legacyblue", "blueberry", "old-lilac"):
            self.assertEqual(self.engine.search_memory(term, project_path=self.path), [])
            self.assertEqual(self.call(mode="search", query=term, include_stale=True)["results"], [])
            for data in (change, self.call(), self.call(mode="summary", include_stale=True)):
                self.assertNotIn(term, str(data))
        self.assertIn("old-lilac", str(self.engine.decision_history(project_path=self.path)))
        self.delete(entry["id"])
        self.assertEqual(self.engine.decision_history(project_path=self.path), [])
        with closing(sqlite3.connect(self.engine._private_memory.path)) as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM workspace_revisions").fetchone()[0], 0)
        self.save(entry["id"], "recreated")
        self.assertNotIn("old-lilac", str(self.engine.decision_history(project_path=self.path)))
        self.assertNotIn("periwinkle", str(self.call()))  # an old version link cannot bind to a new ID

    def test_full_reference_survives_entry_limit_until_revoked(self):
        entry = self.save("decision:earliest", "private rationale")
        reference, = self.engine._owner_rationale_decisions(self.project)
        self.publish_decisions([reference])
        project = self.project.project_id
        with self.engine._private_memory._database(write=True) as db:
            for i in range(MAX_SYNC_ENTRIES):
                key, version = f"decision:new-{i}", f"{i:032x}"
                db.execute("INSERT INTO entries VALUES ('workspace', ?, ?, 'newer', ?)", (project, key, version))
                record_revision(db, project, key, version, None)

        limited = self.call(mode="summary")
        self.assertTrue(limited["source_limit"])
        self.assertNotIn("cursor", limited)
        self.assertNotIn("earliest", str(limited))
        full = self.call()
        self.assertEqual(full, self.call(mode="full"))
        self.assertIn(reference, full["devam_md"])
        self.assertNotIn("private rationale", str(full))
        self.assertEqual(full["sha256"], hashlib.sha256(full["devam_md"].encode()).hexdigest())
        for client in (self.client(external_worker="first"),
                       self.client(external_workflows=True, external_owner_fingerprint="a" * 64)):
            with patch.object(self.engine._private_memory, "_database", side_effect=AssertionError):
                self.assertNotIn("earliest", str(self.call(client)))
        self.engine.reject_memory_decision(entry["id"], "withdrawn", project_path=self.path,
                                           expected_version=entry["version"])
        revoked = self.call()
        self.assertNotIn("earliest", str(revoked))
        self.assertIn("No rationale recorded", revoked["devam_md"])

    def test_full_references_ignore_byte_limits_and_respect_versions_and_scope(self):
        self.project = self.engine.init_project(self.path, workspace_type=WorkspaceType.RESEARCH)
        older = self.save("decision:older", "private rationale")
        newer = self.save("decision:newer", "new choice")
        reference, = self.engine._owner_rationale_decisions(self.project)
        other = self.root / "other"
        other.mkdir()
        self.engine.init_project(other)
        foreign = self.engine.set_memory("workspace", "decision:foreign", "foreign", project_path=other)
        personal = self.engine.set_memory("personal", "decision:personal", "personal")
        note = self.save("ordinary", "note")
        unrelated = [f"workspace:{row['id']} (version {row['version'][:12]})"
                     for row in (foreign, personal, note)]
        self.publish_decisions(["Manual decision", reference + ", " + ", ".join(unrelated)])
        for limit, size in (("MAX_SYNC_BYTES", 20), ("MAX_ENTRY_BYTES", 15)):
            with self.subTest(limit=limit), patch("oksoko.memory_projection." + limit, size):
                self.assertTrue(self.call(mode="summary")["source_limit"])
                self.assertEqual(self.call()["checkpoint"]["decisions"], ["Manual decision", reference])
        self.save(older["id"], "changed", expected_version=older["version"])
        kept = REFERENCE_PREFIX + f"workspace:{newer['id']} (version {newer['version'][:12]})"
        self.assertEqual(self.call()["checkpoint"]["decisions"], ["Manual decision", kept])
        self.delete(newer["id"])
        self.assertEqual(self.call()["checkpoint"]["decisions"], ["Manual decision", "No rationale recorded"])

    def test_full_reference_needs_only_legacy_metadata_and_fails_closed_without_storage(self):
        reference = REFERENCE_PREFIX + "workspace:decision:legacy (version abcdef012345)"
        self.publish_decisions([reference])
        private = self.engine._private_memory
        self.assertIn("No rationale recorded", self.call()["devam_md"])
        self.assertFalse(private.path.exists())
        with private._database(write=True) as db:
            db.execute("INSERT INTO entries VALUES ('workspace', ?, 'decision:legacy', 'private', 'abcdef01234567')",
                       (self.project.project_id,))

        def metadata_only(action, table, column, *args):
            if action == sqlite3.SQLITE_READ and table == "entries" and column == "value":
                return sqlite3.SQLITE_DENY
            return sqlite3.SQLITE_OK

        with private._database() as db, patch.object(private, "_database", return_value=nullcontext(db)):
            db.set_authorizer(metadata_only)
            self.assertIn(reference, self.call()["devam_md"])

    def test_conflict_review_and_supersession_remove_only_the_revoked_source(self):
        old = self.save("decision-policy", "purple choice")
        new = self.save("decision_policy", "orange choice")
        self.publish_decisions(self.engine._owner_rationale_decisions(self.project))
        initial = self.call(mode="summary")
        self.assertIn("purple choice", str(initial))
        self.assertIn("orange choice", str(initial))
        conflict, = self.engine.list_memory_conflicts(project_path=self.path)
        self.engine.resolve_memory_conflict(conflict["conflict_id"], "keep_right", project_path=self.path)
        change = self.delta(initial)
        self.assertEqual(len(change["deleted"]), 1)
        self.assertNotIn("purple", str(change))
        full = self.call()
        self.assertNotIn(old["id"], str(full))
        self.assertIn(new["id"], str(full))
        self.assertEqual(self.engine.search_memory("purple", project_path=self.path), [])
        latest = self.save("decision:recent", "green choice")
        self.engine.supersede_memory_decision(new["id"], latest["id"], "replacement", project_path=self.path,
                                              expected_old_version=new["version"],
                                              expected_new_version=latest["version"])
        after = self.delta(change)
        self.assertEqual(len(after["deleted"]), 1)
        self.assertIn("green choice", str(after))
        self.assertNotIn("orange", str(after))
        self.assertNotIn(old["id"], str(after))
        self.assertIn("No rationale recorded", self.call()["devam_md"])
        self.assertEqual(len(self.engine.decision_history(project_path=self.path)), 3)

    def test_stale_opt_in_and_priority_under_pressure(self):
        with patch("oksoko.memory_projection.utc_now_iso", return_value="2001-01-01T00:00:00Z"):
            self.save("old", "antique")
            self.save("pin:safety", "pinned warning")
        self.assertNotIn("antique", str(self.call(mode="summary")))
        self.assertIn("antique", str(self.call(mode="summary", include_stale=True)))
        self.assertTrue(self.call(mode="search", query="antique", include_stale=True)["results"])
        self.save("decision:latest", "approved target")
        self.save("risk:charge", "double charge")
        self.save("open:tests", "run checks")
        for i in range(MAX_ITEMS + 3):
            self.save(f"routine-{i}", f"routine item {i}")
        self.notes.write_text("x" * 10000 + "\n[PIN] human priority\nRisk: human risk\n", encoding="utf-8")
        summary = self.call(mode="summary")
        self.assertTrue(summary["truncated"])
        self.assertGreater(summary["omitted"], 0)
        for text in ("approved target", "run checks", "double charge", "pinned warning", "human priority", "human risk"):
            self.assertIn(text, str(summary))
        self.assertEqual(self.delta(summary)["mode"], "unchanged")
        self.assertEqual(self.engine.get_memory("workspace", "old", project_path=self.path)["value"], "antique")

    def test_repeated_priorities_fit_exactly_and_truncation_tracks_the_source(self):
        priorities = "\n".join((
            "[PIN] Keep the backup", "Risk: Duplicate writes", "[PIN] Preserve audit logs",
            "Approved decision: Keep the old schema", "Open work: Test restore",
            "- [ ] Check logs", "[PIN] Verify permissions", "Risk: ",
        ))
        priorities = priorities.ljust(EXCERPT_CHARS - 4, "x") + " end"
        self.notes.write_text("Routine notes\n" + priorities, encoding="utf-8")
        summary = self.call(mode="summary")
        item, = summary["items"]
        self.assertEqual(item["text"], priorities)
        self.assertTrue(item["truncated"])
        self.assertTrue(summary["truncated"])

        self.notes.write_text(priorities, encoding="utf-8")
        delta = self.delta(summary)
        item, = delta["changed"]
        self.assertEqual(item["text"], priorities)
        self.assertFalse(item["truncated"])
        self.assertFalse(delta["truncated"])

    def test_priority_overflow_retains_approval_and_open_work_in_both_languages(self):
        for pin, risk, approved, decision, work in (
            ("[PIN]", "Risk:", "Approved decision:", "Decision:", "Open work:"),
            ("[SABİT]", "Kritik:", "Onaylı karar:", "Karar:", "Açık iş:"),
        ):
            with self.subTest(approved=approved):
                required = [
                    f"{pin} first", f"{risk} first", f"{pin} second", f"{risk} second",
                    f"{approved} Retain the previous schema through the end of next week",
                    f"{work} Test restore in staging and verify the rollback logs",
                    "- [ ] Verify alerts",
                ]
                notes = "\n".join([
                    *(f"{approved} previous {i}" for i in range(30)), *required,
                    *(f"{decision} draft {i} " + "x" * 400 for i in range(30)),
                ])
                excerpt = _excerpt(notes)
                self.assertLessEqual(len(excerpt), EXCERPT_CHARS)
                for line in required:
                    self.assertIn(line, excerpt.splitlines())
                self.assertIn(f"{decision} draft 29 ", excerpt)
                self.assertTrue(excerpt.endswith("…"))

    def test_draft_cannot_displace_repeated_priorities_even_at_exact_capacity(self):
        for pin, risk, draft in (("[PIN]", "Risk:", "Decision:"), ("[SABİT]", "Kritik:", "Karar:")):
            lines = [f"{tag} issue {i}" for i in range(4) for tag in (pin, risk)]
            required = "\n".join([*lines, "Approved: Keep the backup", "Open: Test restore", "- [ ] Audit"])
            proposal = f"{draft} pending " + "x" * EXCERPT_CHARS
            with self.subTest(draft=draft):
                excerpt = _excerpt(required + "\n" + proposal)
                self.assertTrue(excerpt.startswith(required + "\n" + draft + " pending "))
                self.assertEqual(len(excerpt), EXCERPT_CHARS)
                self.assertTrue(excerpt.endswith("…"))
                exact = required.ljust(EXCERPT_CHARS, "x")
                self.assertEqual(_excerpt(proposal + "\n" + exact), exact)
                self.assertEqual(_excerpt(exact + "\n" + proposal), exact)

    def test_bilingual_search_exact_ids_filenames_redaction_and_fts_parity(self):
        self.save("ops", "Kimlik doğrulama hatası. Veritabanı yedekleme. See setup.py")
        self.save("misc", "Authentication failure. Set up setup py")
        self.save("release-2026", "Production deployment requires approval")
        self.save("password", "privatepasswordmarker")
        self.save("key", "API_KEY=privatecredentialmarker")
        queries = {"login error": {"ops", "misc"}, "giriş sorunu": {"ops", "misc"},
                   "database backup": {"ops"}, "yayına alma": {"release-2026"},
                   "release-2026": {"release-2026"}, "setup.py": {"ops"},
                   "privatepasswordmarker": set(), "privatecredentialmarker": set()}
        with patch("socket.socket.connect", side_effect=AssertionError("network access")):
            for query, ids in queries.items():
                with self.subTest(query=query):
                    results = self.call(mode="search", query=query)["results"]
                    self.assertEqual({item["entry_id"] for item in results}, ids)
                    self.assertEqual(results, self.engine.search_memory(query, project_path=self.path))
                    with patch("oksoko.memory_layers._fts_matches",
                               side_effect=sqlite3.OperationalError("no such module: fts5")):
                        self.assertEqual(results, self.call(mode="search", query=query)["results"])
        self.assertNotIn("privatepasswordmarker", str(self.call(mode="summary")))
        self.assertNotIn("privatecredentialmarker", str(self.call(mode="summary")))

    def test_legacy_delete_purges_revisions_even_if_an_older_writer_reuses_the_id(self):
        note = self.save("item", "never restore this prior value")
        self.save("item", "second value", expected_version=note["version"])
        with self.engine._private_memory._database(write=True) as db:
            db.execute("DELETE FROM entries WHERE workspace_id = ?", (self.project.project_id,))
            db.execute("INSERT INTO entries VALUES ('workspace', ?, 'item', 'new', 'new-version')",
                       (self.project.project_id,))
        entry, = self.engine.decision_history(project_path=self.path)
        self.assertEqual(entry["revisions"], [])
        self.assertEqual(entry["value"], "new")

    def test_each_priority_group_survives_an_overflowing_scan(self):
        self.save("pin:safety", "required pin")
        self.save("risk:charge", "required risk")
        self.save("open:tests", "required work")
        with self.engine._private_memory._database(write=True) as db:
            db.executemany("INSERT INTO entries VALUES ('workspace', ?, ?, ?, ?)",
                           [(self.project.project_id, f"decision:{i}", f"policy {i}", str(i))
                            for i in range(140)])
        summary = self.call(mode="summary")
        self.assertTrue(summary["source_limit"])
        for text in ("required pin", "required risk", "required work", "policy 139"):
            self.assertIn(text, str(summary))

    def test_checkpoint_limits_do_not_shorten_the_legacy_read(self):
        client = self.client(read_only=False)
        session = self.register(client, "first")
        self.call(client, name="oksoko_checkpoint", summary="Progress", next_step="Continue",
                  completed_items=["x" * 4096] * 10 + ["final marker"], **session)
        limited = self.call(client, mode="summary")
        self.assertTrue(limited["source_limit"])
        self.assertNotIn("cursor", limited)
        self.assertIn("final marker", self.call(client)["devam_md"])
        self.call(client, name="oksoko_close_session", **session)

    def test_source_limits_and_lru_eviction_require_fresh_context(self):
        server = self.client(multi_project=True)
        base = self.call(server, mode="summary")
        for i in range(MAX_PROJECTS):
            other = self.root / f"other-{i}"
            other.mkdir()
            self.engine.init_project(other)
            self.call(server, mode="summary", project_path=str(other))
        self.assertEqual(len(server._memory_sync._projects), MAX_PROJECTS)
        self.assertTrue(self.delta(base, server)["reset"])
        self.save("over", "z" * (MAX_ENTRY_BYTES + 1))
        limited = self.call(mode="summary")
        self.assertTrue(limited["source_limit"])
        self.assertTrue(limited["truncated"])
        self.assertNotIn("cursor", limited)
        self.assertNotIn("zzzz", str(limited))

    def auto_read(self, previous=None, server=None, **args):
        if previous is not None:
            args.setdefault("cursor", previous["cursor"])
            args.setdefault("context_retained", True)
        return self.call(server, mode="auto", **args)

    def test_auto_mode_tiny_note_returns_full_with_cursor_and_reduces_transfer(self):
        text = ("Short project note for adaptive memory test. " * 3)[:120]
        self.assertEqual(len(text), 120)
        self.notes.write_text(text, encoding="utf-8")

        summary_wire = json.dumps(self.call(self.client(), mode="summary"), indent=2, sort_keys=True)
        first = self.auto_read()
        auto_wire = json.dumps(first, indent=2, sort_keys=True)

        self.assertEqual(first["mode"], "full")
        self.assertEqual(first["devam_md"], text)
        self.assertEqual(first["sha256"], hashlib.sha256(text.encode("utf-8")).hexdigest())
        self.assertFalse(first["truncated"])
        self.assertNotIn("reset", first)
        self.assertRegex(first["cursor"], r"^[0-9a-f]{64}$")
        self.assertLess(len(auto_wire), len(summary_wire))

        unchanged = self.auto_read(first)
        self.assertEqual(unchanged["mode"], "unchanged")
        self.assertEqual(unchanged["cursor"], first["cursor"])
        self.assertFalse(unchanged["truncated"])
        self.assertLess(len(json.dumps(unchanged)), 240)

        edited_text = text + "\nAdded a short line."
        self.notes.write_text(edited_text, encoding="utf-8")
        edited = self.auto_read(unchanged)
        self.assertEqual(edited["mode"], "full")
        self.assertEqual(edited["devam_md"], edited_text)
        self.assertEqual(edited["sha256"], hashlib.sha256(edited_text.encode("utf-8")).hexdigest())
        self.assertFalse(edited["truncated"])
        self.assertNotIn("reset", edited)
        self.assertNotEqual(edited["cursor"], unchanged["cursor"])

        self.notes.unlink()
        deleted = self.auto_read(edited)
        self.assertEqual(deleted["mode"], "full")
        self.assertEqual(deleted["devam_md"], "")
        self.assertEqual(deleted["sha256"], hashlib.sha256(b"").hexdigest())
        self.assertFalse(deleted["truncated"])
        self.assertEqual(self.auto_read(deleted)["mode"], "unchanged")

        self.notes.write_text(
            f"API_KEY=privateautofixture999\n{STATE_START}\nlegacy-hidden-block\n{STATE_END}\n",
            encoding="utf-8",
        )
        redacted = self.auto_read(deleted)
        self.assertEqual(redacted["mode"], "full")
        self.assertNotIn("privateautofixture999", redacted["devam_md"])
        self.assertNotIn("legacy-hidden-block", redacted["devam_md"])
        self.assertNotIn("privateautofixture999", repr(self.server._memory_sync._projects))

    def test_auto_mode_large_note_uses_summary_and_delta_and_transitions_safely(self):
        original = "Başlangıç.\n" + "a" * 5480 + " middle " + "b" * 5501
        self.assertEqual(len(original), 11000)
        self.notes.write_text(original, encoding="utf-8")

        first = self.auto_read()
        self.assertEqual(first["mode"], "summary")
        self.assertTrue(first["truncated"])
        self.assertFalse(first["reset"])
        self.assertRegex(first["cursor"], r"^[0-9a-f]{64}$")
        self.assertNotIn("devam_md", first)

        unchanged = self.auto_read(first)
        self.assertEqual(unchanged["mode"], "unchanged")
        self.assertTrue(unchanged["truncated"])
        self.assertLess(len(json.dumps(unchanged)), 240)

        updated = original[:5500] + "PATCHED" + original[5501:]
        self.notes.write_text(updated, encoding="utf-8")
        delta = self.auto_read(unchanged)
        self.assertEqual(delta["mode"], "delta")
        self.assertTrue(delta["truncated"])
        item, = delta["changed"]
        edit = item["edit"]
        start = edit["start"]
        self.assertEqual(original[:start] + edit["insert"] + original[start + edit["delete"]:], updated)
        self.assertLess(len(json.dumps(delta, ensure_ascii=False)), 1400)

        # Shrinking from a retained summary to a tiny note switches cleanly to full with reset=True.
        tiny = "Now a tiny note."
        self.notes.write_text(tiny, encoding="utf-8")
        shrank = self.auto_read(delta)
        self.assertEqual(shrank["mode"], "full")
        self.assertTrue(shrank["reset"])
        self.assertFalse(shrank["truncated"])
        self.assertEqual(shrank["devam_md"], tiny)

        # Explicit delta against a full-auto baseline safely resets to summary instead of emitting key deltas.
        explicit_delta = self.delta(shrank)
        self.assertEqual(explicit_delta["mode"], "summary")
        self.assertTrue(explicit_delta["reset"])

        # Growing from a tiny full baseline to a large note resets to summary, then continues with delta.
        tiny_base = self.auto_read()
        self.assertEqual(tiny_base["mode"], "full")
        self.notes.write_text(original, encoding="utf-8")
        grew = self.auto_read(tiny_base)
        self.assertEqual(grew["mode"], "summary")
        self.assertTrue(grew["reset"])
        self.assertTrue(grew["truncated"])
        self.notes.write_text(updated, encoding="utf-8")
        after_grow = self.auto_read(grew)
        self.assertEqual(after_grow["mode"], "delta")
        self.assertEqual(len(after_grow["changed"]), 1)

    def test_auto_mode_workspace_entries_non_dev_and_source_limits(self):
        self.notes.write_text("Tiny note", encoding="utf-8")
        entry = self.save("open:task", "Must remain visible")
        with_entries = self.auto_read()
        self.assertEqual(with_entries["mode"], "summary")
        self.assertIn("Must remain visible", str(with_entries))
        self.assertEqual(self.auto_read(with_entries)["mode"], "unchanged")
        self.save("open:task", "Updated visible entry", expected_version=entry["version"])
        changed = self.auto_read(with_entries)
        self.assertEqual(changed["mode"], "delta")
        self.assertEqual([item["text"] for item in changed["changed"]], ["Updated visible entry"])

        # Non-development project: tiny/absent checkpoint -> full; oversized checkpoint -> summary.
        research = self.root / "research"
        research.mkdir()
        self.engine.init_project(research, workspace_type=WorkspaceType.RESEARCH)
        mp = self.client(multi_project=True)
        empty_res = self.auto_read(server=mp, project_path=str(research))
        self.assertEqual(empty_res["mode"], "full")
        self.assertIsNone(empty_res["checkpoint"])
        self.assertFalse(empty_res["truncated"])
        self.assertEqual(self.auto_read(empty_res, server=mp, project_path=str(research))["mode"], "unchanged")

        res_writer = self.client(bound_project_path=research, read_only=False)
        sess = self.call(res_writer, name="oksoko_register_session", provider="first", project_path=str(research))
        self.call(
            res_writer, name="oksoko_checkpoint", project_path=str(research),
            session_id=sess["session_id"], fencing_token=sess["fencing_token"],
            summary="x" * (AUTO_FULL_MAX_CHARS + 200), next_step="Continue",
        )
        self.call(res_writer, name="oksoko_close_session", project_path=str(research),
                  session_id=sess["session_id"], fencing_token=sess["fencing_token"])
        large_res = self.auto_read(server=self.client(multi_project=True), project_path=str(research))
        self.assertEqual(large_res["mode"], "summary")
        self.assertTrue(large_res["truncated"])

        # Incomplete source limit suppresses cursor in auto mode too.
        self.save("over", "z" * (MAX_ENTRY_BYTES + 1))
        limited = self.auto_read(changed)
        self.assertEqual(limited["mode"], "summary")
        self.assertTrue(limited["source_limit"])
        self.assertTrue(limited["reset"])
        self.assertNotIn("cursor", limited)

    def test_auto_mode_safe_resets_across_compaction_scope_handover_and_revocation(self):
        for label, content, expected_mode in (
            ("tiny", "Small retained note.", "full"),
            ("large", "L" * 11000, "summary"),
        ):
            with self.subTest(case=label):
                self.notes.write_text(content, encoding="utf-8")
                for flags in (
                    {"context_retained": False},
                    {"context_retained": True, "context_compacted": True},
                    {"context_retained": True, "cursor": "invalid"},
                    {"context_retained": True, "cursor": ""},
                    {"context_retained": True, "include_stale": True},
                    {"cursor": "not-retained-only"},
                ):
                    base = self.auto_read()
                    self.assertEqual(base["mode"], expected_mode)
                    call_args = dict(flags)
                    if "cursor" not in call_args:
                        call_args["cursor"] = base["cursor"]
                    reply = self.call(mode="auto", **call_args)
                    self.assertEqual(reply["mode"], expected_mode)
                    self.assertTrue(reply["reset"])

                # TTL expiration, reinitialization, reconnect.
                base = self.auto_read()
                self.server._memory_sync._projects[self.project.project_id].seen -= TTL_SECONDS + 1
                self.assertTrue(self.auto_read(base)["reset"])

                base = self.auto_read()
                self.server.handle_message({"jsonrpc": "2.0", "id": 1, "method": "initialize"})
                self.assertTrue(self.auto_read(base)["reset"])

                base = self.auto_read()
                self.server.serve_stdio(io.BytesIO(), io.BytesIO())
                self.assertTrue(self.auto_read(base)["reset"])

                # Mid-serialization change withholds reply and preserves delivered cursor.
                base = self.auto_read()
                self.notes.write_text(content + " transient-auto-marker", encoding="utf-8")

                def withdraw(data):
                    encoded = redact_data(data)
                    self.notes.write_text(content, encoding="utf-8")
                    return encoded

                with patch("oksoko.mcp_server.redact_data", side_effect=withdraw):
                    denied = self.call(denied=True, mode="auto", cursor=base["cursor"], context_retained=True)
                self.assertIn("UNAUTHORIZED", str(denied))
                self.assertNotIn("transient-auto-marker", str(denied))
                self.assertEqual(self.auto_read(base)["mode"], "unchanged")

        # Director handover on same connection resets cursor.
        self.notes.write_text("Handover note", encoding="utf-8")
        writer = self.client(read_only=False)
        first = self.register(writer, "first")
        before = self.auto_read(server=writer)
        self.assertEqual(before["mode"], "full")
        self.call(writer, name="oksoko_close_session", **first)
        second = self.register(writer, "second")
        after = self.auto_read(before, server=writer)
        self.assertEqual(after["mode"], "full")
        self.assertTrue(after["reset"])
        self.assertEqual(after["devam_md"], "Handover note")

        # Revocation blocks auto reads completely.
        self.engine.update_project_config(self.path, allowed_providers=["first"])
        denied = self.call(writer, denied=True, mode="auto", cursor=after["cursor"], context_retained=True)
        self.assertIn("UNAUTHORIZED", str(denied))
        self.assertNotIn("Handover note", str(denied))
        self.call(writer, name="oksoko_close_session", **second)
        self.engine.update_project_config(self.path, allowed_providers=["first", "second"])

        # Owner change, project switch, worker restriction, and strict schema validation.
        ext = self.client(external_workflows=True, external_owner_fingerprint="a" * 64)
        ext_base = self.auto_read(server=ext)
        ext._external_owner_fingerprint = "b" * 64
        self.assertTrue(self.auto_read(ext_base, server=ext)["reset"])

        other = self.root / "other-auto"
        other.mkdir()
        self.engine.init_project(other)
        (other / "devam.md").write_text("Other project note", encoding="utf-8")
        mp = self.client(multi_project=True)
        mp_base = self.auto_read(server=mp)
        switched = self.auto_read(mp_base, server=mp, project_path=str(other))
        self.assertEqual(switched["mode"], "full")
        self.assertTrue(switched["reset"])
        self.assertEqual(switched["devam_md"], "Other project note")
        self.assertNotIn("Handover note", str(switched))

        with patch.dict(os.environ, {"OKSOKO_MANAGED_ROLE": "worker"}):
            self.call(mp, mode="auto", denied=True)

        for bad in (
            {"mode": "auto", "query": "text"},
            {"mode": "auto", "cursor": "x" * 129},
            {"mode": "auto", "context_retained": 1},
            {"mode": "auto", "context_compacted": "yes"},
            {"mode": "auto", "owner": "self"},
        ):
            with self.subTest(bad=bad):
                self.assertEqual(self.call(denied=True, **bad)["error"]["code"], -32602)

    def test_decision_reference_delimiter_and_turkish_priority_kind(self):
        tricky = self.save("decision:auth (v1), workspace:embedded", "keep oauth")
        normal = self.save("decision:storage", "use sqlite")
        more_id = self.save("decision:ops (v2), +2 more", "keep alerts")

        refs = [
            f"workspace:{tricky['id']} (version {tricky['version'][:12]})",
            f"workspace:{normal['id']} (version {normal['version'][:12]})",
            f"workspace:{more_id['id']} (version {more_id['version'][:12]})",
        ]
        line = REFERENCE_PREFIX + ", ".join(refs) + ", +1 more"
        entries = [tricky, normal, more_id]
        self.assertEqual(live_decisions([line], entries), [REFERENCE_PREFIX + ", ".join(refs)])

        # Revoking the tricky ID leaves the remaining live decisions intact.
        self.assertEqual(
            live_decisions([line], [normal, more_id]),
            [REFERENCE_PREFIX + ", ".join(refs[1:])],
        )

        # A forged/revoked entry embedding a live decision's literal string cannot impersonate it.
        forged_body = (
            f"workspace:decision:fake, workspace:{normal['id']} (version {normal['version'][:12]}) "
            f"(version 000000000000)"
        )
        self.assertEqual(
            live_decisions([REFERENCE_PREFIX + forged_body], [normal]),
            ["No rationale recorded"],
        )

        # Turkish dotted uppercase tags resolve cleanly.
        self.assertEqual(priority_kind("SABİT:rule"), "pinned")
        self.assertEqual(priority_kind("SABİTLENMİŞ:rule"), "pinned")
        self.assertEqual(priority_kind("KRİTİK:alert"), "risk")
