"""Deterministic offline coverage for workspace memory retrieval and review."""

from __future__ import annotations

import io
import json
import os
import sqlite3
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import patch

from oksoko import memory_layers
from oksoko.adapters.fake import FakeAdapter, FakeScriptStep
from oksoko.adapters.registry import AdapterRegistry
from oksoko.cli import main as cli_main
from oksoko.config import GlobalConfig, resolve_paths
from oksoko.conversation import ConversationService
from oksoko.core import OksokoEngine, PolicyViolationError
from oksoko.memory import MemoryConflictError
from oksoko.models import CheckpointRecord, Mode, WorkspaceType, utc_now_iso


class MemorySearchAndConflictTests(unittest.TestCase):
    def setUp(self) -> None:
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.paths = resolve_paths(root / "private")
        self.adapter = FakeAdapter("fixture")
        self.engine = self.reopen()
        self.alpha, self.beta = root / "alpha", root / "beta"
        self.alpha.mkdir()
        self.beta.mkdir()
        self.alpha_id = self.engine.init_project(self.alpha, workspace_type=WorkspaceType.RESEARCH).project_id
        self.beta_id = self.engine.init_project(self.beta, workspace_type=WorkspaceType.RESEARCH).project_id

    def reopen(self) -> OksokoEngine:
        return OksokoEngine(paths=self.paths, registry=AdapterRegistry([self.adapter]),
                            config=GlobalConfig(allowed_providers=[self.adapter.name], max_retries=0))

    def save(self, entry_id: str, value: str, **options) -> dict:
        return self.engine.set_memory("workspace", entry_id, value, project_path=self.alpha, **options)

    def cli(self, *args: str, expected: int = 0):
        output, errors = io.StringIO(), io.StringIO()
        with redirect_stdout(output), redirect_stderr(errors):
            status = cli_main(["--project", str(self.alpha), *args], engine=self.engine)
        self.assertEqual(status, expected, errors.getvalue())
        if expected:
            return errors.getvalue()
        self.assertEqual(errors.getvalue(), "")
        return json.loads(output.getvalue())

    def test_search_scopes_multiple_layers_and_references_original_sources(self) -> None:
        self.save("migration", "Heliotrope alpha workspace")
        self.engine.set_memory("workspace", "migration", "Heliotrope beta workspace", project_path=self.beta)
        self.engine.set_memory("personal", "migration", "Heliotrope personal")
        chats = ConversationService(self.engine)
        for scope in (self.alpha_id, self.beta_id, None):
            chat = chats.create_chat(workspace_id=scope)
            self.adapter.enqueue(FakeScriptStep(stdout="Heliotrope chat reply"))
            chats.send(chat["id"], "Heliotrope chat question", "turn", workspace_id=scope)
            if scope == self.alpha_id:
                alpha_chat = chat["id"]

        results = self.engine.search_memory("heliotrope", project_path=self.alpha)
        self.assertTrue(all(hit["project_id"] == self.alpha_id for hit in results))
        indexed = {(hit["layer"], hit["entry_id"]): hit for hit in results}
        self.assertEqual(set(indexed), {("workspace", "migration"), ("conversation", alpha_chat)})
        entry = indexed["workspace", "migration"]
        self.assertEqual(entry, {
            "advisory_rank": 1, "project_id": self.alpha_id, "layer": "workspace", "entry_id": "migration",
            "provenance": "owner_entry", "snippet": "Heliotrope alpha workspace",
            "source_ref": "memory.db:workspace:migration",
        })
        self.assertEqual(indexed["conversation", alpha_chat]["source_ref"], f"conversation:{alpha_chat}")
        self.assertEqual(indexed["conversation", alpha_chat]["provenance"], "workspace_chat")
        with self.assertRaises(PolicyViolationError):
            self.engine.search_memory("heliotrope", project_path=self.alpha, workspace_id=self.beta_id)

        lease = self.engine.store.create_director_session(self.alpha_id, self.adapter.name, Mode.SOLO)
        hits = self.engine.search_memory(lease.session_id, project_path=self.alpha)
        state, = [hit for hit in hits if hit["layer"] == "operational"]
        self.assertEqual((state["entry_id"], state["source_ref"], state["provenance"]),
                         ("state", "operational:state", "runtime_state"))
        self.assertEqual(self.engine.search_memory(lease.session_id, project_path=self.beta), [])

        checkpoint = CheckpointRecord(
            checkpoint_id="cp-fixture", project_id=self.alpha_id, session_id=lease.session_id, task_id=None,
            director_provider=self.adapter.name, workers=[], summary="Ultraviolet checkpoint",
            completed_items=[], pending_items=[], decisions=[], test_evidence=[], failed_attempts=[], open_issues=[],
            next_step="", git_snapshot={}, created_at=utc_now_iso(),
        )
        self.engine.store.save_checkpoint(checkpoint, expected_session_id=lease.session_id,
                                          expected_fencing_token=lease.fencing_token)
        published, = self.engine.search_memory("ultraviolet", project_path=self.alpha)
        self.assertEqual((published["layer"], published["entry_id"], published["source_ref"], published["provenance"]),
                         ("workspace", "checkpoint:cp-fixture", "checkpoint:cp-fixture", "published_checkpoint"))
        self.assertEqual(self.engine.search_memory("ultraviolet", project_path=self.beta), [])

    def test_search_rejects_secret_matches_and_redacts_before_snippet(self) -> None:
        self.save("password", "private-fixture-value")
        self.save("rotate", "API_KEY=fixture-secret-value " + "padding " * 40 + "violet")
        violet, = self.engine.search_memory("violet", project_path=self.alpha)
        self.assertIn("violet", violet["snippet"])
        self.assertNotIn("fixture-secret-value", violet["snippet"])
        self.assertEqual(self.engine.search_memory("fixture-secret-value", project_path=self.alpha), [])
        password, = self.engine.search_memory("password", project_path=self.alpha)
        self.assertEqual(password["snippet"], "[REDACTED]")

    def test_fts_and_fallback_match_normalized_unicode_and_stable_rank(self) -> None:
        self.save("a", "ＣＡＦÉ alpha café")
        self.save("b", "café alpha")
        self.save("c", "caféteria alphabet")
        self.save("punctuation", "markers with %_ here")
        with closing(sqlite3.connect(":memory:")) as db:
            try:
                db.execute("CREATE VIRTUAL TABLE available USING fts5(value)")
            except sqlite3.OperationalError as exc:
                self.assertEqual(str(exc), "no such module: fts5")
                has_fts = False
            else:
                has_fts = True
        with patch.object(memory_layers, "_literal_matches", wraps=memory_layers._literal_matches) as fallback:
            normal = self.engine.search_memory("café ALPHA", project_path=self.alpha)
            self.assertEqual(fallback.call_count, int(not has_fts))
        with patch.object(memory_layers, "_fts_matches", side_effect=sqlite3.OperationalError("no such module: fts5")):
            unavailable = self.engine.search_memory("café ALPHA", project_path=self.alpha)
        with patch.object(memory_layers, "_fts_matches", side_effect=AssertionError("special syntax used FTS")):
            special = self.engine.search_memory('"café" +ALPHA', project_path=self.alpha)
            literal, = self.engine.search_memory("%_", project_path=self.alpha)
            self.assertEqual(self.engine.search_memory("café OR alpha", project_path=self.alpha), [])
        self.assertEqual(normal, unavailable)
        self.assertEqual(normal, special)
        self.assertEqual([(hit["entry_id"], hit["advisory_rank"]) for hit in normal], [("a", 3), ("b", 2)])
        self.assertEqual(literal["entry_id"], "punctuation")

    def test_conflict_detection_is_scoped_and_preserves_pending_entries(self) -> None:
        entries = {
            "Deploy_Mode": "staging", "deploy-mode": "production", "copy": " STAGING ",
            "old-policy": "Service rollout uses the west region only",
            "new-policy": "Service rollout uses the east region only",
        }
        for key, value in entries.items():
            self.save(key, value)
        self.engine.set_memory("workspace", "Deploy_Mode", "production", project_path=self.beta)
        self.engine.set_memory("personal", "Deploy_Mode", "production")
        queue = self.reopen().list_memory_conflicts(project_path=self.alpha)
        reasons = {(item["left_id"], item["right_id"]): item["reason"] for item in queue}
        self.assertEqual(reasons, {
            ("Deploy_Mode", "deploy-mode"): "matching_key",
            ("Deploy_Mode", "copy"): "duplicate_value",
            ("new-policy", "old-policy"): "lexical_overlap",
        })
        self.assertTrue(all(item["status"] == "pending" and item["project_id"] == self.alpha_id for item in queue))
        self.assertEqual(self.engine.list_memory_conflicts(project_path=self.beta), [])
        with self.assertRaises(KeyError):
            self.engine.resolve_memory_conflict(queue[0]["conflict_id"], "keep_right", project_path=self.beta)
        with self.assertRaises(PolicyViolationError):
            self.engine.list_memory_conflicts(project_path=self.beta, workspace_id=self.alpha_id)
        self.assertEqual({item["id"]: item["value"] for item in self.engine.list_memory(
            "workspace", project_path=self.alpha,
        )}, entries)

    def test_review_actions_and_persistent_audit(self) -> None:
        expectations = {
            "keep_left": ("resolved", {"left"}),
            "keep_right": ("resolved", {"right"}),
            "keep_both": ("resolved", {"left", "right"}),
            "dismiss": ("dismissed", {"left", "right"}),
        }
        for action, (status, retained) in expectations.items():
            with self.subTest(action=action):
                left = f"{action} left"
                right = f"{action} right"
                first = self.save(left, f"unique value for {action}")
                second = self.save(right, f"unique value for {action}")
                conflict, = self.engine.list_memory_conflicts(project_path=self.alpha)
                reviewed = self.engine.resolve_memory_conflict(conflict["conflict_id"], action, project_path=self.alpha)
                self.assertEqual((reviewed["status"], reviewed["action"], reviewed["reviewed_by"]),
                                 (status, action, "owner"))
                self.assertTrue(reviewed["reviewed_at"])
                self.assertEqual((reviewed["left_version"], reviewed["right_version"]),
                                 (first["version"], second["version"]))
                engine = self.reopen()
                self.assertIn(reviewed, engine.list_memory_conflicts(project_path=self.alpha, status=status))
                self.assertEqual(engine.list_memory_conflicts(project_path=self.alpha), [])
                with self.assertRaises(MemoryConflictError):
                    engine.resolve_memory_conflict(conflict["conflict_id"], "dismiss", project_path=self.alpha)
                entries = engine.list_memory("workspace", project_path=self.alpha)
                self.assertEqual({entry["id"] for entry in entries}, {f"{action} {side}" for side in retained})
                for entry in entries:
                    engine.delete_memory("workspace", entry["id"], project_path=self.alpha, confirm=True)

    def test_stale_keep_one_cannot_remove_updated_or_recreated_entry(self) -> None:
        self.save("a", "same initial value")
        original = self.save("b", "same initial value")
        old, = self.engine.list_memory_conflicts(project_path=self.alpha)
        updated = self.save("b", "replacement text", expected_version=original["version"])
        self.engine.delete_memory("workspace", "b", project_path=self.alpha, confirm=True)
        recreated = self.save("b", "same initial value")
        self.assertNotEqual(updated["version"], recreated["version"])
        with self.assertRaisesRegex(MemoryConflictError, "changed"):
            self.engine.resolve_memory_conflict(old["conflict_id"], "keep_left", project_path=self.alpha)
        stale, fresh = self.engine.list_memory_conflicts(project_path=self.alpha)
        self.assertTrue(stale["stale"])
        self.assertFalse(fresh["stale"])
        self.assertEqual(self.engine.get_memory("workspace", "b", project_path=self.alpha), recreated)

    def test_legacy_entries_and_concurrent_writes_queue_one_pair(self) -> None:
        with self.engine._private_memory._database(write=True) as db:
            db.executemany("INSERT INTO entries VALUES ('workspace', ?, ?, 'matching legacy value', ?)",
                           ((self.alpha_id, entry, entry) for entry in ("old-a", "old-b")))
        self.assertEqual(len(self.engine.list_memory_conflicts(project_path=self.alpha)), 1)
        self.assertEqual(len(self.reopen().list_memory_conflicts(project_path=self.alpha)), 1)

        engines = [self.reopen(), self.reopen()]
        with ThreadPoolExecutor(max_workers=2) as pool:
            writes = [pool.submit(engine.set_memory, "workspace", f"new-{index}", "matching new value",
                                  project_path=self.beta) for index, engine in enumerate(engines)]
            for write in writes:
                write.result()
        pair, = self.reopen().list_memory_conflicts(project_path=self.beta)
        self.assertEqual((pair["left_id"], pair["right_id"]), ("new-0", "new-1"))

    def test_cli_json_and_owner_context(self) -> None:
        self.save("left", "violet")
        self.save("right", "violet")
        results = self.cli("memory", "search", "violet", "--json")["results"]
        self.assertEqual([hit["entry_id"] for hit in results], ["left", "right"])
        conflict, = self.cli("memory", "conflicts", "--json")["conflicts"]
        args = ("memory", "resolve", conflict["conflict_id"], "--action", "keep_both", "--json")
        with patch.dict(os.environ, {"OKSOKO_MANAGED_ROLE": "worker"}):
            self.assertIn("Managed workers", self.cli(*args, expected=1))
        reviewed = self.cli(*args)
        self.assertEqual(reviewed["status"], "resolved")
        self.assertEqual(self.cli("memory", "conflicts", "--json"), {"conflicts": []})
        self.assertEqual(self.cli("memory", "conflicts", "--status", "all", "--json"), {"conflicts": [reviewed]})
