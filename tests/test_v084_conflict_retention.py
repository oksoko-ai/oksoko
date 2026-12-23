"""Regression tests for bounded workspace memory conflict history."""

from __future__ import annotations

import json
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch
from uuid import NAMESPACE_URL, uuid5

from oksoko import memory_layers
from oksoko.memory_layers import PrivateMemoryStore


class ConflictRetentionTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.memory = PrivateMemoryStore(self.root)

    def save(self, entry_id, value, *, project="alpha", version=None):
        return self.memory.set("workspace", project, entry_id, value, expected_version=version)

    def pending(self, project="alpha"):
        return self.memory.list_conflicts(project)

    def add_pair(self, name, *, project="alpha"):
        self.save(f"{name}-a", name, project=project)
        self.save(f"{name}-b", name, project=project)
        return self.pending(project)[-1]

    def review(self, conflict, action):
        return self.memory.resolve_conflict(conflict["project_id"], conflict["conflict_id"], action)

    def test_per_write_cap_prefers_reason_then_other_id(self):
        value = "service rollout uses the west region only"
        self.save("a-lexical", "service rollout uses the east region only")
        self.save("z-duplicate", value)
        self.save("b-duplicate", value)
        self.save("deploy_mode", "production")
        with patch.object(memory_layers, "MAX_CONFLICTS_PER_ENTRY_WRITE", 2):
            self.save("deploy-mode", value)

        pairs = [(row["left_id"], row["right_id"], row["reason"]) for row in self.pending()
                 if "deploy-mode" in (row["left_id"], row["right_id"])]
        self.assertEqual(pairs, [
            ("deploy-mode", "deploy_mode", "matching_key"),
            ("b-duplicate", "deploy-mode", "duplicate_value"),
        ])

    def test_pending_cap_evicts_stale_before_older_fresh_rows(self):
        older_fresh = self.add_pair("amber")
        stale = self.add_pair("cobalt")
        with patch.object(memory_layers, "MAX_PENDING_CONFLICTS_PER_PROJECT", 2):
            self.save("cobalt-b", "cobalt", version=stale["right_version"])
            kept, replacement = self.pending()
            self.assertEqual(kept, older_fresh)
            self.assertNotEqual(replacement["conflict_id"], stale["conflict_id"])
            self.assertFalse(replacement["stale"])

            newest = self.add_pair("jade")
            self.assertEqual(self.pending(), [replacement, newest])

    def test_small_workspace_retains_stale_pending_rows(self):
        old = self.add_pair("amber")
        with patch.object(memory_layers, "MAX_PENDING_CONFLICTS_PER_PROJECT", 3):
            self.save("amber-b", "amber", version=old["right_version"])
        stale, fresh = self.pending()
        self.assertEqual(stale, {**old, "stale": True})
        self.assertFalse(fresh["stale"])

    def test_reviewed_cap_preserves_active_suppressions_even_above_cap(self):
        active_left = self.review(self.add_pair("amber"), "keep_left")
        self.review(self.add_pair("cobalt"), "dismiss")
        active_right = self.review(self.add_pair("jade"), "keep_right")
        obsolete_left = self.review(self.add_pair("onyx"), "keep_left")
        self.save("onyx-b", "updated-onyx", version=obsolete_left["right_version"])
        self.review(self.add_pair("quartz"), "keep_both")
        obsolete_right = self.review(self.add_pair("ruby"), "keep_right")
        self.save("ruby-a", "updated-ruby", version=obsolete_right["left_version"])
        newest = self.add_pair("sapphire")

        with patch.object(memory_layers, "MAX_REVIEWED_CONFLICT_HISTORY_PER_PROJECT", 4):
            newest = self.review(newest, "keep_both")
        self.assertEqual(self.memory.list_conflicts("alpha", status="all"),
                         [active_left, active_right, obsolete_right, newest])

        with patch.object(memory_layers, "MAX_REVIEWED_CONFLICT_HISTORY_PER_PROJECT", 1):
            self.save("garnet", "garnet")
        self.assertEqual(self.memory.list_conflicts("alpha", status="all"), [active_left, active_right])
        visible = {row["id"] for row in self.memory.list("workspace", "alpha")}
        self.assertTrue({"amber-a", "jade-b", "onyx-b", "ruby-a"} <= visible)
        self.assertTrue(visible.isdisjoint({"amber-b", "jade-a"}))

    def test_churn_prunes_only_the_written_project(self):
        self.review(self.add_pair("amber", project="beta"), "dismiss")
        self.review(self.add_pair("cobalt", project="beta"), "keep_both")
        self.add_pair("jade", project="beta")
        self.add_pair("onyx", project="beta")
        beta_history = self.memory.list_conflicts("beta", status="all")

        with patch.multiple(memory_layers, MAX_PENDING_CONFLICTS_PER_PROJECT=1,
                            MAX_REVIEWED_CONFLICT_HISTORY_PER_PROJECT=1):
            self.review(self.add_pair("amber"), "dismiss")
            self.review(self.add_pair("cobalt"), "keep_both")
            self.add_pair("jade")
            self.add_pair("onyx")

        self.assertEqual(self.memory.list_conflicts("beta", status="all"), beta_history)
        self.assertEqual(len(self.memory.list_conflicts("alpha", status="all")), 2)

    def test_repeated_value_writes_bound_the_pending_queue(self):
        started = time.monotonic()
        for index in range(80):
            self.save(f"entry-{index:03d}", "shared value")
        self.assertLess(time.monotonic() - started, 30)
        self.assertEqual(len(self.pending()), memory_layers.MAX_PENDING_CONFLICTS_PER_PROJECT)

    def test_legacy_projection_matches_bounded_initialized_queue(self):
        with self.memory._database(write=True) as db:
            db.executemany("INSERT INTO entries VALUES ('workspace', 'alpha', ?, 'shared value', ?)",
                           ((f"entry-{index:03d}", str(index)) for index in range(80)))

        with patch.multiple(memory_layers, MAX_CONFLICTS_PER_ENTRY_WRITE=3,
                            MAX_PENDING_CONFLICTS_PER_PROJECT=7):
            read_only = PrivateMemoryStore(self.root, read_only=True)
            with patch.object(memory_layers, "_conflict_reason", wraps=memory_layers._conflict_reason) as reason:
                projected = read_only.list_conflicts("alpha")
            self.assertLessEqual(reason.call_count, 3 * 80)

            self.save("standalone", "unrelated")

        expected_pairs = [(0, 77), (0, 78), (1, 78), (2, 78), (0, 79), (1, 79), (2, 79)]
        expected_ids = []
        for left, right in expected_pairs:
            identity = json.dumps(["alpha", f"entry-{left:03d}", str(left), f"entry-{right:03d}", str(right)])
            expected_ids.append(f"mc-{uuid5(NAMESPACE_URL, identity).hex}")
        self.assertEqual([row["conflict_id"] for row in projected], expected_ids)
        self.assertEqual([{**row, "created_at": None} for row in self.pending()], projected)

    def test_legacy_projection_keeps_highest_priority_when_truncated(self):
        with self.memory._database(write=True) as db:
            db.executemany("INSERT INTO entries VALUES ('workspace', 'alpha', ?, ?, ?)", [
                ("a-lexical", "service rollout uses the east region only", "1"),
                ("deploy_mode", "production", "2"),
                ("deploy-mode", "service rollout uses the west region only", "3"),
            ])
        with patch.multiple(memory_layers, MAX_CONFLICTS_PER_ENTRY_WRITE=3,
                            MAX_PENDING_CONFLICTS_PER_PROJECT=1):
            projected = PrivateMemoryStore(self.root, read_only=True).list_conflicts("alpha")
            self.assertEqual([(row["left_id"], row["right_id"], row["reason"]) for row in projected],
                             [("deploy-mode", "deploy_mode", "matching_key")])
            self.save("standalone", "unrelated")
            persisted = self.pending()
            self.assertEqual([{**row, "created_at": None} for row in persisted], projected)

    def test_legacy_initialization_prunes_existing_stale_rows(self):
        old = self.add_pair("amber")
        with self.memory._database(write=True) as db:
            db.execute("DELETE FROM memory_conflict_scans WHERE project_id = 'alpha'")
            db.execute("UPDATE entries SET version = 'new' WHERE layer = 'workspace' "
                       "AND workspace_id = 'alpha' AND id = 'amber-b'")

        with patch.object(memory_layers, "MAX_PENDING_CONFLICTS_PER_PROJECT", 1):
            projected, = self.pending()
            self.save("standalone", "unrelated")
        persisted, = self.pending()
        self.assertNotEqual(projected["conflict_id"], old["conflict_id"])
        self.assertEqual({**persisted, "created_at": None}, projected)
