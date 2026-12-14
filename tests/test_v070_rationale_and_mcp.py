"""Offline tests for P-08 (auto-success rationale) and P-03 (MCP checkpoint write scope)."""

from __future__ import annotations

import json
import tempfile
import unittest
from dataclasses import asdict
from pathlib import Path

from oksoko.adapters.fake import FakeAdapter, FakeScriptStep
from oksoko.adapters.registry import AdapterRegistry
from oksoko.config import GlobalConfig, resolve_paths
from oksoko.core import NO_RATIONALE_RECORDED, OksokoEngine
from oksoko.mcp_server import (
    MAX_CHECKPOINT_NOTE_CHARS, MAX_CHECKPOINT_NOTE_ITEMS, MAX_CHECKPOINT_NOTES_TOTAL_CHARS, TOOLS_SPEC,
    OksokoMCPServer,
)
from oksoko.models import TaskStatus, WorkspaceType

PRIVATE_VALUE = "Use the lavender schema because zebra-private-fixture-7731"
PRIVATE_REPLY = "agent-reply-private-fixture-5520"


class _EngineCase(unittest.TestCase):
    def setUp(self) -> None:
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.paths = resolve_paths(self.root / "state")
        self.adapter = FakeAdapter("fixture")
        self.engine = self.reopen()
        self.proj = self.root / "alpha"
        self.proj.mkdir()
        self.project = self.engine.init_project(self.proj, workspace_type=WorkspaceType.DEVELOPMENT)

    def reopen(self) -> OksokoEngine:
        return OksokoEngine(paths=self.paths, registry=AdapterRegistry([self.adapter]),
                            config=GlobalConfig(allowed_providers=[self.adapter.name], max_retries=0))

    def run_task(self, engine: OksokoEngine | None = None, reply: str = PRIVATE_REPLY, **kwargs):
        self.adapter.enqueue(FakeScriptStep(stdout=reply))
        outcome = (engine or self.engine).run_managed_task(project_path=self.proj, prompt="Do the work", **kwargs)
        self.assertEqual(outcome.task.status, TaskStatus.SUCCEEDED)
        return (engine or self.engine).store.get_latest_checkpoint(self.project.project_id), outcome


class AutoSuccessRationaleTests(_EngineCase):
    def test_static_fallback_is_reproduced_without_decisions_and_is_explicit_about_it(self) -> None:
        self.engine.set_memory("workspace", "notes", "unrelated owner note", project_path=self.proj)
        cp, _ = self.run_task()
        self.assertEqual(cp.summary, "Task completed successfully.")
        self.assertIn(NO_RATIONALE_RECORDED, cp.decisions)
        self.assertEqual(NO_RATIONALE_RECORDED, "No rationale recorded")
        # Nothing technical is invented and nothing from the agent reply is persisted.
        self.assertNotIn(PRIVATE_REPLY, json.dumps(asdict(cp)))

    def test_marker_also_present_without_any_owner_memory(self) -> None:
        cp, _ = self.run_task()
        self.assertIn(NO_RATIONALE_RECORDED, cp.decisions)

    def test_owner_decisions_are_linked_by_reference_not_copied(self) -> None:
        entry = self.engine.set_memory("workspace", "decision:schema", PRIVATE_VALUE, project_path=self.proj)
        self.engine.set_memory("workspace", "notes", "not-a-decision-fixture-note", project_path=self.proj)
        self.engine.set_memory("personal", "decision", "personal-decision-fixture", project_path=None)
        cp, _ = self.run_task(include_personal_memory=True)
        rationale = [line for line in cp.decisions if "Rationale source" in line]
        self.assertEqual(len(rationale), 1, cp.decisions)
        self.assertIn("workspace:decision:schema", rationale[0])
        self.assertIn(entry["version"][:12], rationale[0])
        self.assertNotIn(NO_RATIONALE_RECORDED, cp.decisions)
        blob = json.dumps(asdict(cp))
        for private in (PRIVATE_VALUE, "zebra-private-fixture-7731", PRIVATE_REPLY,
                        "not-a-decision-fixture-note", "personal-decision-fixture"):
            self.assertNotIn(private, blob)
        self.assertEqual(cp.summary, "Task completed successfully.")

    def test_reference_ids_are_redacted_and_bounded(self) -> None:
        self.engine.set_memory("workspace", "decision:" + "x" * 100, "v", project_path=self.proj)
        for index in range(12):
            self.engine.set_memory("workspace", f"decision-{index:02d}", "v", project_path=self.proj)
        cp, _ = self.run_task()
        rationale = [line for line in cp.decisions if "Rationale source" in line]
        self.assertEqual(len(rationale), 1)
        self.assertLess(len(rationale[0]), 600)

    def test_deleting_owner_entry_stops_private_data_and_reference_reappearing(self) -> None:
        self.engine.set_memory("workspace", "decision", PRIVATE_VALUE, project_path=self.proj)
        first, _ = self.run_task()
        self.assertIn("workspace:decision", " ".join(first.decisions))
        self.engine.delete_memory("workspace", "decision", project_path=self.proj, confirm=True)
        reopened = self.reopen()
        second, _ = self.run_task(engine=reopened)
        self.assertNotEqual(first.checkpoint_id, second.checkpoint_id)
        self.assertNotIn("workspace:decision", " ".join(second.decisions))
        self.assertIn(NO_RATIONALE_RECORDED, second.decisions)
        prompt = self.adapter.calls[-1].prompt
        self.assertNotIn("zebra-private-fixture-7731", prompt)
        self.assertNotIn("zebra-private-fixture-7731", json.dumps(asdict(second)))
        memory_text, _ = reopened.memory.read(self.proj)
        self.assertNotIn("zebra-private-fixture-7731", memory_text)
        # The earlier checkpoint never held the value either.
        self.assertNotIn("zebra-private-fixture-7731", json.dumps(asdict(first)))

    def test_deleting_all_workspace_memory_removes_links_and_prompt_context(self) -> None:
        for name in ("decision", "decision:b", "notes"):
            self.engine.set_memory("workspace", name, PRIVATE_VALUE, project_path=self.proj)
        self.run_task()
        for name in ("decision", "decision:b", "notes"):
            self.engine.delete_memory("workspace", name, project_path=self.proj, confirm=True)
        cp, _ = self.run_task()
        self.assertEqual([line for line in cp.decisions if "Rationale source" in line], [])
        self.assertIn(NO_RATIONALE_RECORDED, cp.decisions)
        self.assertNotIn("zebra-private-fixture-7731", self.adapter.calls[-1].prompt)

    def test_decision_deleted_during_run_is_not_linked(self) -> None:
        self.engine.set_memory("workspace", "decision", PRIVATE_VALUE, project_path=self.proj)
        original = self.adapter.build_command
        deleted = []

        def deleting_build(request):
            if not deleted:
                # The owner deletes the entry after the prompt was assembled but before checkpointing.
                self.engine.delete_memory("workspace", "decision", project_path=self.proj, confirm=True)
                deleted.append(True)
            return original(request)

        self.adapter.build_command = deleting_build
        cp, _ = self.run_task()
        self.assertTrue(deleted)
        self.assertNotIn("Rationale source", " ".join(cp.decisions))
        self.assertIn(NO_RATIONALE_RECORDED, cp.decisions)

    def test_checkpoint_structure_and_markdown_handover_stay_compatible(self) -> None:
        self.engine.set_memory("workspace", "decision", PRIVATE_VALUE, project_path=self.proj)
        cp, outcome = self.run_task()
        self.assertEqual(outcome.checkpoint_id, cp.checkpoint_id)
        self.assertEqual(cp.next_step, "Ready for next task.")
        self.assertEqual(cp.completed_items, ["Do the work"])
        self.assertTrue(all(isinstance(item, str) for item in cp.decisions))
        self.assertTrue(cp.decisions[0].startswith("Completed in "))
        rendered, _ = self.engine.memory.read(self.proj)
        self.assertIn("### Decisions & Rationale", rendered)
        self.assertIn("workspace:decision", rendered)
        self.assertNotIn("zebra-private-fixture-7731", rendered)


class McpCheckpointScopeTests(_EngineCase):
    def setUp(self) -> None:
        super().setUp()
        self._id = 0

    def server(self, *, read_only: bool = False) -> OksokoMCPServer:
        server = OksokoMCPServer(self.engine, bound_project_path=self.proj, read_only=read_only)
        server.handle_message({"jsonrpc": "2.0", "id": 0, "method": "initialize"})
        return server

    def call(self, server: OksokoMCPServer, name: str, arguments: dict):
        self._id += 1
        return server.handle_message({"jsonrpc": "2.0", "id": self._id, "method": "tools/call",
                                      "params": {"name": name, "arguments": arguments}})

    def register(self, server: OksokoMCPServer) -> dict:
        reply = self.call(server, "oksoko_register_session",
                          {"project_path": str(self.proj), "provider": self.adapter.name})
        return json.loads(reply["result"]["content"][0]["text"])

    def checkpoint_args(self, session: dict, **extra) -> dict:
        return {"project_path": str(self.proj), "session_id": session["session_id"],
                "fencing_token": session["fencing_token"], "summary": "s", "next_step": "n", **extra}

    def test_legacy_defect_reproduced_fields_were_dropped_and_now_persist(self) -> None:
        server = self.server()
        session = self.register(server)
        reply = self.call(server, "oksoko_checkpoint", self.checkpoint_args(
            session, failed_attempts=["tried A"], open_issues=["issue B"]))
        self.assertNotIn("error", reply)
        cp = self.engine.store.get_latest_checkpoint(self.project.project_id)
        self.assertEqual(cp.failed_attempts, ["tried A"])
        self.assertEqual(cp.open_issues, ["issue B"])

    def test_schema_discovery_write_readback_and_prompt_delivery(self) -> None:
        server = self.server()
        tools = server.handle_message({"jsonrpc": "2.0", "id": 99, "method": "tools/list"})["result"]["tools"]
        schema = next(tool for tool in tools if tool["name"] == "oksoko_checkpoint")["inputSchema"]
        for field in ("failed_attempts", "open_issues"):
            self.assertEqual(schema["properties"][field]["type"], "array")
            self.assertEqual(schema["properties"][field]["items"]["type"], "string")
            self.assertEqual(schema["properties"][field]["maxItems"], MAX_CHECKPOINT_NOTE_ITEMS)
            self.assertNotIn(field, schema["required"])
        self.assertNotIn("test_evidence", schema["properties"])
        self.assertIs(schema.get("additionalProperties"), False)

        session = self.register(server)
        reply = self.call(server, "oksoko_checkpoint", self.checkpoint_args(
            session, failed_attempts=["Tried flag --fast: segfault", "password=hunter2-fixture failed"],
            open_issues=["Flaky login test needs a fix"]))
        self.assertFalse(reply["result"]["isError"], reply)
        cp = self.engine.store.get_latest_checkpoint(self.project.project_id)
        self.assertEqual(cp.test_evidence, [])
        self.assertEqual(cp.open_issues, ["Flaky login test needs a fix"])
        self.assertNotIn("hunter2-fixture", json.dumps(asdict(cp)))

        read = self.call(server, "oksoko_read_memory", {"project_path": str(self.proj)})
        text = json.loads(read["result"]["content"][0]["text"])["devam_md"]
        self.assertIn("Tried flag --fast: segfault", text)
        self.assertIn("Flaky login test needs a fix", text)
        self.assertNotIn("hunter2-fixture", text)
        self.assertIn("### Verification & Test Evidence\n- None", text)

        self.call(server, "oksoko_close_session", {
            "project_path": str(self.proj), "session_id": session["session_id"],
            "fencing_token": session["fencing_token"]})
        self.run_task(reply="ok")
        prompt = self.adapter.calls[-1].prompt
        self.assertIn("Flaky login test needs a fix", prompt)
        self.assertIn("Tried flag --fast: segfault", prompt)

    def test_legacy_client_without_new_fields_unchanged(self) -> None:
        server = self.server()
        session = self.register(server)
        reply = self.call(server, "oksoko_checkpoint", self.checkpoint_args(session, decisions=["d1"]))
        self.assertFalse(reply["result"]["isError"])
        cp = self.engine.store.get_latest_checkpoint(self.project.project_id)
        self.assertEqual((cp.failed_attempts, cp.open_issues, cp.test_evidence, cp.decisions),
                         ([], [], [], ["d1"]))

    def test_test_evidence_is_rejected(self) -> None:
        server = self.server()
        session = self.register(server)
        reply = self.call(server, "oksoko_checkpoint", self.checkpoint_args(
            session, test_evidence=["all tests passed"]))
        self.assertEqual(reply["error"]["code"], -32602)
        self.assertIn("test_evidence", reply["error"]["message"])
        self.assertIsNone(self.engine.store.get_latest_checkpoint(self.project.project_id))

    def test_malformed_and_oversized_values_rejected_without_writing(self) -> None:
        server = self.server()
        session = self.register(server)
        bad_values = {
            "string-not-array": "oops",
            "non-string-item": [1],
            "null-item": [None],
            "nul-byte": ["a\x00b"],
            "blank-item": ["   "],
            "item-too-long": ["x" * (MAX_CHECKPOINT_NOTE_CHARS + 1)],
            "too-many-items": ["x"] * (MAX_CHECKPOINT_NOTE_ITEMS + 1),
            "total-too-long": ["x" * MAX_CHECKPOINT_NOTE_CHARS] * (MAX_CHECKPOINT_NOTES_TOTAL_CHARS
                                                               // MAX_CHECKPOINT_NOTE_CHARS + 1),
        }
        for field in ("failed_attempts", "open_issues"):
            for label, value in bad_values.items():
                with self.subTest(field=field, case=label):
                    reply = self.call(server, "oksoko_checkpoint", self.checkpoint_args(session, **{field: value}))
                    self.assertEqual(reply["error"]["code"], -32602, reply)
        self.assertIsNone(self.engine.store.get_latest_checkpoint(self.project.project_id))

    def test_limits_boundary_accepted(self) -> None:
        server = self.server()
        session = self.register(server)
        items = ["y" * (MAX_CHECKPOINT_NOTES_TOTAL_CHARS // MAX_CHECKPOINT_NOTE_ITEMS)] * MAX_CHECKPOINT_NOTE_ITEMS
        reply = self.call(server, "oksoko_checkpoint", self.checkpoint_args(session, open_issues=items))
        self.assertFalse(reply["result"]["isError"], reply)

    def test_read_only_mode_rejects_and_hides_tool(self) -> None:
        writer = self.server()
        session = self.register(writer)
        server = self.server(read_only=True)
        names = {tool["name"] for tool in server.handle_message(
            {"jsonrpc": "2.0", "id": 98, "method": "tools/list"})["result"]["tools"]}
        self.assertNotIn("oksoko_checkpoint", names)
        reply = self.call(server, "oksoko_checkpoint", self.checkpoint_args(
            session, failed_attempts=["x"], open_issues=["y"]))
        self.assertTrue(reply["result"]["isError"])
        self.assertIn("read-only", reply["result"]["content"][0]["text"])
        self.assertIsNone(self.engine.store.get_latest_checkpoint(self.project.project_id))

    def test_published_schema_matches_spec_constants(self) -> None:
        spec = next(tool for tool in TOOLS_SPEC if tool["name"] == "oksoko_checkpoint")
        self.assertEqual(spec["inputSchema"]["properties"]["failed_attempts"]["items"]["maxLength"],
                         MAX_CHECKPOINT_NOTE_CHARS)


if __name__ == "__main__":
    unittest.main()
