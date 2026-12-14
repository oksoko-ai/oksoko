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
    def test_a02_bare_id_list_audit_is_rejected_as_omitted(self):
        reports = {"alpha": finding("first bug"), "beta": finding("second bug")}
        result = FindingTests.simulate(self, reports, fix=True, audit_output="alpha:F-01 beta:F-01")
        self.assertEqual(result["status"], "stopped")
        self.assertFalse(result["audit_coverage_complete"])
        self.assertEqual(result["audit_missing_findings"], ["alpha:F-01", "beta:F-01"])


if __name__ == "__main__":
    unittest.main()
