"""Regression tests for non-destructive workspace decision history."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
import sqlite3

from oksoko.memory import MemoryConflictError
from oksoko.memory_layers import PrivateMemoryStore, search_workspace_memory


class TestDecisionHistory(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.store = PrivateMemoryStore(Path(self.temp.name))

    def tearDown(self) -> None:
        self.temp.cleanup()

    def test_keep_one_conflict_preserves_losing_entry(self) -> None:
        left = self.store.set("workspace", "project-a", "decision-a", "Use SQLite", expected_version=None)
        right = self.store.set("workspace", "project-a", "decision-b", "Use SQLite", expected_version=None)
        conflict = self.store.list_conflicts("project-a")[0]

        self.store.resolve_conflict("project-a", conflict["conflict_id"], "keep_left")

        self.assertEqual(self.store.list("workspace", "project-a", "decision-b")[0]["version"], right["version"])
        self.assertEqual(self.store.list("workspace", "project-a", "decision-a")[0]["version"], left["version"])
        self.assertEqual(self.store.history("project-a", "decision-a")[0]["relations"], [])
        self.assertEqual(self.store.history("project-a", "decision-b")[0]["relations"], [])

    def _entry(self, entry_id: str, text: str, project: str = "project-a") -> dict:
        return self.store.set("workspace", project, entry_id, text, expected_version=None)

    def test_supersede_is_explicit_and_history_preserves_full_old_record(self) -> None:
        old = self._entry("old", "Use legacy storage")
        new = self._entry("new", "Use SQLite")
        unrelated = self._entry("unrelated", "Keep audit logs")
        history_before = self.store.history("project-a")
        self.assertEqual(len(history_before), 3)
        relation = self.store.supersede("project-a", "old", "new", "Approved replacement",
                                        expected_old_version=old["version"], expected_new_version=new["version"],
                                        source="owner review", scope="architecture")
        self.assertEqual(relation["relation_type"], "superseded")
        self.assertEqual(self.store.list("workspace", "project-a", "old")[0]["value"], "Use legacy storage")
        old_history = self.store.history("project-a", "old")[0]
        self.assertEqual(old_history["value"], "Use legacy storage")
        self.assertEqual(old_history["relations"][0]["relation_type"], "superseded")
        self.assertEqual(old_history["relations"][0]["target_id"], "new")
        self.assertEqual(old_history["relations"][0]["rationale"], "Approved replacement")
        self.assertEqual(old_history["relations"][0]["source"], "owner review")
        self.assertEqual(old_history["relations"][0]["scope"], "architecture")
        self.store.set("workspace", "project-a", "old", "Edited after supersession",
                       expected_version=old["version"])
        self.assertEqual(self.store.history("project-a", "old")[0]["value"], "Use legacy storage")
        self.assertEqual({item["id"] for item in self.store.active_workspace_entries("project-a")},
                         {"new", "unrelated"})

    def test_reject_and_intentional_delete_have_distinct_semantics(self) -> None:
        rejected = self._entry("rejected", "Do not ship")
        deleted = self._entry("deleted", "Remove this intentionally")
        self.store.reject("project-a", "rejected", "Fails review", expected_version=rejected["version"])
        self.assertEqual(self.store.list("workspace", "project-a", "rejected")[0]["value"], "Do not ship")
        self.assertEqual(self.store.history("project-a", "rejected")[0]["relations"][0]["relation_type"], "rejected")
        self.assertTrue(self.store.delete("workspace", "project-a", "deleted"))
        self.assertEqual(self.store.list("workspace", "project-a", "deleted"), [])

    def test_self_link_missing_or_cross_project_target_and_ambiguous_scope_rejected(self) -> None:
        item = self._entry("a", "Decision A")
        with self.assertRaises(ValueError):
            self.store.supersede("project-a", "a", "a", "self", expected_old_version=item["version"],
                                 expected_new_version=item["version"])
        for missing in ("missing",):
            with self.assertRaises(KeyError):
                self.store.supersede("project-a", "a", missing, "missing target",
                                     expected_old_version=item["version"], expected_new_version="absent")
        self._entry("foreign", "Decision in another project", "project-b")
        with self.assertRaises(KeyError):
            self.store.supersede("project-a", "a", "foreign", "cross project",
                                 expected_old_version=item["version"], expected_new_version="foreign-v1")
        self.assertEqual(self.store.history("project-b", "foreign")[0]["relations"], [])

    def test_cycle_detection_rejects_two_and_three_node_cycles(self) -> None:
        versions = {name: self._entry(name, f"Decision {name}")["version"] for name in "abc"}
        self.store.supersede("project-a", "a", "b", "replace a", expected_old_version=versions["a"],
                             expected_new_version=versions["b"])
        with self.assertRaises(ValueError):
            self.store.supersede("project-a", "b", "a", "cycle", expected_old_version=versions["b"],
                                 expected_new_version=versions["a"])
        self.store.supersede("project-a", "b", "c", "replace b", expected_old_version=versions["b"],
                             expected_new_version=versions["c"])
        with self.assertRaises(ValueError):
            self.store.supersede("project-a", "c", "a", "long cycle", expected_old_version=versions["c"],
                                 expected_new_version=versions["a"])

    def test_stale_version_conflict_and_partial_write_rollback(self) -> None:
        old = self._entry("old", "Old decision")
        new = self._entry("new", "New decision")
        self.store.set("workspace", "project-a", "new", "Concurrent update", expected_version=new["version"])
        with self.assertRaises(MemoryConflictError):
            self.store.supersede("project-a", "old", "new", "stale", expected_old_version=old["version"],
                                 expected_new_version=new["version"])
        self.assertEqual(self.store.history("project-a", "old")[0]["relations"], [])

        with sqlite3.connect(self.store.path) as db:
            db.execute("CREATE TABLE decision_relations (relation_id TEXT PRIMARY KEY, project_id TEXT NOT NULL, "
                       "entry_id TEXT NOT NULL, relation_type TEXT NOT NULL, target_id TEXT, entry_version TEXT NOT NULL, "
                       "entry_value TEXT NOT NULL, rationale TEXT NOT NULL, source TEXT NOT NULL, "
                       "scope TEXT NOT NULL, created_at TEXT NOT NULL)")
            db.execute("CREATE TRIGGER abort_relation BEFORE INSERT ON decision_relations "
                       "BEGIN SELECT RAISE(ABORT, 'simulated interruption'); END")
        current_new = self.store.list("workspace", "project-a", "new")[0]
        with self.assertRaises(sqlite3.IntegrityError):
            self.store.supersede("project-a", "old", "new", "interrupted",
                                 expected_old_version=old["version"], expected_new_version=current_new["version"])
        with sqlite3.connect(self.store.path) as db:
            db.execute("DROP TRIGGER abort_relation")
        self.assertEqual(self.store.history("project-a", "old")[0]["relations"], [])
        self.assertEqual(self.store.list("workspace", "project-a", "old")[0]["value"], "Old decision")

    def test_active_decision_ranks_first_and_unrelated_active_decisions_remain_visible(self) -> None:
        active = self._entry("approved", "policy " * 1)
        self._entry("other", "policy audit")
        first = self._entry("old-000", "policy " * 20)
        self.store.supersede("project-a", first["id"], "approved", "Current approved decision",
                             expected_old_version=first["version"], expected_new_version=active["version"])
        with sqlite3.connect(self.store.path) as db:
            db.executemany("INSERT INTO entries VALUES ('workspace', 'project-a', ?, ?, ?)",
                           ((f"old-{index:03}", "policy " * 20, f"version-{index}") for index in range(1, 499)))
            db.executemany("INSERT INTO decision_relations VALUES (?, 'project-a', ?, 'superseded', 'approved', ?, ?, ?, 'owner', 'project-a', '2026-01-01T00:00:00Z')",
                           ((f"relation-{index}", f"old-{index:03}", f"version-{index}",
                             "policy " * 20, "Current approved decision") for index in range(1, 499)))
        entries = self.store.list_for_search("workspace", "project-a")
        results = search_workspace_memory("project-a", {"workspace": entries}, "policy")
        self.assertEqual(results[0]["entry_id"], "approved")
        self.assertIn("other", {row["entry_id"] for row in results})

    def test_legacy_five_column_writer_round_trip_ignores_relation_table(self) -> None:
        old = self._entry("old", "Old decision")
        new = self._entry("new", "New decision")
        self.store.supersede("project-a", "old", "new", "migration round trip",
                             expected_old_version=old["version"], expected_new_version=new["version"])
        with sqlite3.connect(self.store.path) as db:
            columns = [row[1] for row in db.execute("PRAGMA table_info(entries)")]
            self.assertEqual(columns, ["layer", "workspace_id", "id", "value", "version"])
            db.execute("INSERT INTO entries VALUES (?, ?, ?, ?, ?)",
                       ("workspace", "project-a", "legacy", "Legacy writer still works", "legacy-v1"))
            self.assertEqual(db.execute("SELECT value FROM entries WHERE id = 'old'").fetchone()[0], "Old decision")
        upgraded = PrivateMemoryStore(Path(self.temp.name))
        self.assertEqual(upgraded.list("workspace", "project-a", "legacy")[0]["value"],
                         "Legacy writer still works")
        self.assertEqual(upgraded.history("project-a", "old")[0]["relations"][0]["target_id"], "new")


if __name__ == "__main__":
    unittest.main()
