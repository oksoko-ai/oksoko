"""Targeted regression tests for independent audit findings A-01 through A-10."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from oksoko.memory import DevamMemoryManager, STATE_START
from oksoko.memory_layers import PrivateMemoryStore
from oksoko.security import redact_data
from test_v068_council_command import CouncilCommandCase
from test_v070_council_findings import FindingTests, finding


class AuditRemediationTests(unittest.TestCase):
    def test_a03_structured_redact_data_masks_opaque_values_on_technical_keys(self):
        data = {
            "max_tokens": "sk-live-secret1234567890abcdef",
            "tokenizer": "opaque-secret-value-123456",
            "tokenize": "not-a-known-tokenizer-secret",
            "--max-tokens": "opaque-cli-flag-secret",
            "--tokenizer": "opaque-cli-flag-secret",
            "--tokenize": "opaque-cli-flag-secret",
            "token_count": 10**12,
            "safe_max_tokens": 4096,
            "safe_nested": {
                "max_tokens": 4096,
                "token_budget": "3000",
                "tokenize": "ascii",
                "tokenizer": "bpe",
                "token_count": 120,
            },
        }
        redacted = redact_data(data)
        self.assertEqual(redacted["max_tokens"], "[REDACTED]")
        self.assertEqual(redacted["tokenizer"], "[REDACTED]")
        self.assertEqual(redacted["tokenize"], "[REDACTED]")
        self.assertEqual(redacted["--max-tokens"], "[REDACTED]")
        self.assertEqual(redacted["--tokenizer"], "[REDACTED]")
        self.assertEqual(redacted["--tokenize"], "[REDACTED]")
        self.assertEqual(redacted["token_count"], "[REDACTED]")
        self.assertEqual(redacted["safe_nested"]["max_tokens"], 4096)
        self.assertEqual(redacted["safe_nested"]["token_budget"], "3000")
        self.assertEqual(redacted["safe_nested"]["tokenize"], "ascii")
        self.assertEqual(redacted["safe_nested"]["tokenizer"], "bpe")
        self.assertEqual(redacted["safe_nested"]["token_count"], 120)

    def test_a04_deleted_rejected_decision_recreated_with_same_id_starts_clean(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = PrivateMemoryStore(Path(tmp))
            old = store.set("workspace", "proj1", "decision:auth", "OLD_SECRET_VALUE", expected_version=None)
            store.reject("proj1", "decision:auth", "obsolete", expected_version=old["version"])
            self.assertTrue(store.delete("workspace", "proj1", "decision:auth"))
            recreated = store.set("workspace", "proj1", "decision:auth", "NEW_ACTIVE_VALUE", expected_version=None)
            active = store.active_workspace_entries("proj1")
            self.assertEqual([e["id"] for e in active], ["decision:auth"])
            self.assertEqual(active[0]["value"], "NEW_ACTIVE_VALUE")
            history = store.history("proj1", "decision:auth")
            self.assertEqual(len(history), 1)
            self.assertEqual(history[0]["version"], recreated["version"])
            self.assertEqual(history[0]["value"], "NEW_ACTIVE_VALUE")
            self.assertEqual(history[0]["decision_status"], "active")
            self.assertEqual(history[0]["relations"], [])

    def test_a08_deleting_superseding_decision_keeps_old_decision_superseded(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = PrivateMemoryStore(Path(tmp))
            old = store.set("workspace", "proj1", "decision:old", "Old choice", expected_version=None)
            new = store.set("workspace", "proj1", "decision:new", "New choice", expected_version=None)
            store.supersede(
                "proj1", "decision:old", "decision:new", "Replaced by new choice",
                expected_old_version=old["version"], expected_new_version=new["version"],
            )
            self.assertTrue(store.delete("workspace", "proj1", "decision:new"))
            self.assertEqual(store.active_workspace_entries("proj1"), [])

    def test_a09_three_way_circular_conflict_suppression_is_blocked(self):
        from oksoko.memory_layers import MemoryConflictError
        with tempfile.TemporaryDirectory() as tmp:
            store = PrivateMemoryStore(Path(tmp))
            store.set("workspace", "proj1", "a", "Use PostgreSQL for storage", expected_version=None)
            store.set("workspace", "proj1", "b", "Use PostgreSQL for storage", expected_version=None)
            store.set("workspace", "proj1", "c", "Use PostgreSQL for storage", expected_version=None)
            conflicts = {(c["left_id"], c["right_id"]): c["conflict_id"] for c in store.list_conflicts("proj1")}
            store.resolve_conflict("proj1", conflicts[("a", "b")], "keep_left")   # keeps a, suppresses b
            store.resolve_conflict("proj1", conflicts[("a", "c")], "keep_right")  # keeps c, suppresses a
            with self.assertRaises(MemoryConflictError):
                store.resolve_conflict("proj1", conflicts[("b", "c")], "keep_left")  # cannot keep already-suppressed b
            active_ids = [e["id"] for e in store.list("workspace", "proj1")]
            self.assertEqual(active_ids, ["c"])

    def test_a06_truncated_state_start_block_excluded_from_human_notes(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            huge_block = (
                "Human intro note.\n\n"
                f"{STATE_START}\n"
                "STALE_MANAGED_SECRET_INFO\n"
                + ("x" * (DevamMemoryManager.MAX_NOTES_BYTES + 1000))
                + "\n<!-- OKSOKO:STATE_END -->\n"
            )
            (root / "devam.md").write_text(huge_block, encoding="utf-8")
            mgr = DevamMemoryManager(root / "locks")
            notes = mgr.read_human_notes(root)
            self.assertIn("Human intro note.", notes)
            self.assertNotIn("STALE_MANAGED_SECRET_INFO", notes)
            self.assertNotIn(STATE_START, notes)


class AuditRemediationCouncilTests(CouncilCommandCase):
    def test_a_saved_review_with_only_excerpt_ranges_leaves_the_fixes_open(self):
        import json
        from oksoko.council import Council

        reports = {"alpha": finding("first"), "beta": finding("second")}
        result = FindingTests.simulate(self, reports, fix=True, diff="unchanged")
        path = Path(result["directory"]) / "summary.json"
        saved = json.loads(path.read_text(encoding="utf-8"))
        saved["audit_status"] = "valid"
        saved.pop("audit_sha256", None)
        path.write_text(json.dumps(saved), encoding="utf-8")
        reopened = Council(self.engine, self.repo).read(result["id"], show=True)
        self.assertEqual(reopened["audit_status"], "unresolved")
        self.assertEqual(reopened["audit_missing_findings"], [])
        self.assertIn("no_relevant_change", reopened["audit"])

    def test_a02_structured_audit_rejects_ungrounded_or_wrong_delivery_and_accepts_grounded(self):
        import json as _json
        import re as _re
        reports = {"alpha": finding("first bug"), "beta": finding("second bug")}
        # 1. Bare IDs, generic prose, and ungrounded "diff reviewed" (even in JSON with valid delivery_id) must fail.
        for bad_audit in (
            "alpha:F-01 beta:F-01\nAudit complete",
            "alpha:F-01 | Audit complete\nbeta:F-01 | Audit complete",
            "alpha:F-01 | verified | diff reviewed\nbeta:F-01 | verified | diff reviewed",
            lambda p: "\n".join(
                _json.dumps({
                    "id": fid,
                    "decision": "verified",
                    "delivery_id": _re.search(r"Delivery ID: ([^\s.]+)\.", p).group(1),
                    "evidence": "diff reviewed",
                })
                for fid in ("alpha:F-01", "beta:F-01")
            ),
            lambda p: "\n".join(
                _json.dumps({
                    "id": fid,
                    "decision": "verified",
                    "delivery_id": "0" * 64,
                    "evidence": "+corrected",
                })
                for fid in ("alpha:F-01", "beta:F-01")
            ),
            lambda p: "\n".join(
                _json.dumps({
                    "id": fid,
                    "decision": "no_relevant_change",
                    "delivery_id": _re.search(r"Delivery ID: ([^\s.]+)\.", p).group(1),
                    "evidence": "packet 1",
                })
                for fid in ("alpha:F-01", "beta:F-01")
            ),
            lambda p: "\n".join(
                _json.dumps({
                    "id": fid,
                    "decision": "no_relevant_change",
                    "delivery_id": _re.search(r"Delivery ID: ([^\s.]+)\.", p).group(1),
                    "evidence": "excerpt 10-1429",
                })
                for fid in ("alpha:F-01", "beta:F-01")
            ),
        ):
            result = FindingTests.simulate(self, reports, fix=True, audit_output=bad_audit)
            self.assertEqual(result["status"], "stopped")
            self.assertFalse(result["audit_coverage_complete"])
            self.assertEqual(result["audit_missing_findings"], ["alpha:F-01", "beta:F-01"])

        # 2. Grounded structured JSON with matching delivery_id and verbatim diff snippet must pass.
        good = lambda p: "\n".join(
            _json.dumps({
                "id": fid,
                "decision": "verified",
                "delivery_id": _re.search(r"Delivery ID: ([^\s.]+)\.", p).group(1),
                "evidence": "+corrected",
            })
            for fid in ("alpha:F-01", "beta:F-01")
        )
        ok_result = FindingTests.simulate(self, reports, fix=True, audit_output=good)
        self.assertEqual(ok_result["status"], "needs_review")
        self.assertTrue(ok_result["audit_coverage_complete"])
        self.assertEqual(ok_result["audit_status"], "valid")
        self.assertEqual(ok_result["audit_missing_findings"], [])
        self.assertIn("alpha:F-01", ok_result["audit_findings"])
        self.assertIn("beta:F-01", ok_result["audit_findings"])


if __name__ == "__main__":
    unittest.main()
