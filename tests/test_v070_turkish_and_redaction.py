"""Offline tests for v0.7.0 Slice S6: P-05a (Turkish search & snippets) and P-06 (technical redaction)."""

from __future__ import annotations

import json
import sqlite3
import tempfile
import unicodedata
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

from oksoko import memory_layers
from oksoko.adapters.fake import FakeAdapter
from oksoko.adapters.registry import AdapterRegistry
from oksoko.config import GlobalConfig, resolve_paths
from oksoko.core import OksokoEngine
from oksoko.models import CheckpointRecord, Mode, WorkspaceType, utc_now_iso
from oksoko.security import redact_data, redact_secrets, sanitize_persisted_text


def _has_fts5() -> bool:
    with closing(sqlite3.connect(":memory:")) as db:
        try:
            db.execute("CREATE VIRTUAL TABLE _probe_fts5 USING fts5(value)")
        except sqlite3.OperationalError as exc:
            if str(exc) == "no such module: fts5":
                return False
            raise
        return True


class TurkishSearchAndSnippetTests(unittest.TestCase):
    def setUp(self) -> None:
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.paths = resolve_paths(root / "private")
        self.adapter = FakeAdapter("fixture")
        self.engine = OksokoEngine(
            paths=self.paths,
            registry=AdapterRegistry([self.adapter]),
            config=GlobalConfig(allowed_providers=[self.adapter.name], max_retries=0),
        )
        self.project = root / "proj"
        self.project.mkdir()
        self.project_id = self.engine.init_project(self.project, workspace_type=WorkspaceType.RESEARCH).project_id

    def _save(self, entry_id: str, value: str) -> dict:
        return self.engine.set_memory("workspace", entry_id, value, project_path=self.project)

    def _search_both_paths(self, query: str) -> list[dict]:
        """Run search with FTS5 enabled (if available) and with FTS5 disabled, asserting parity."""
        has_fts = _has_fts5()
        with patch.object(memory_layers, "_literal_matches", wraps=memory_layers._literal_matches) as fallback:
            normal = self.engine.search_memory(query, project_path=self.project)
            if has_fts:
                self.assertEqual(
                    fallback.call_count,
                    0,
                    f"Plain query {query!r} unexpectedly fell back to _literal_matches instead of using FTS5",
                )
        with patch.object(
            memory_layers,
            "_fts_matches",
            side_effect=sqlite3.OperationalError("no such module: fts5"),
        ):
            disabled = self.engine.search_memory(query, project_path=self.project)
        self.assertEqual(normal, disabled, f"FTS5 vs fallback mismatch for query {query!r}")
        return normal

    def test_turkish_tokens_do_not_split_and_fold_bidirectionally(self) -> None:
        self.assertEqual(memory_layers._tokens("İstanbul"), ["istanbul"])
        self.assertEqual(memory_layers._tokens("ŞEHİR"), ["şehir"])
        self.assertEqual(memory_layers._tokens("I\u0307stanbul"), ["istanbul"])
        self.assertEqual(memory_layers._tokens("S\u0327EHI\u0307R"), ["şehir"])

        self._save("city-ist", "İstanbul merkez ofisi")
        self._save("city-sehir", "ŞEHİR planlama notları")
        self._save("city-igdir", "IĞDIR sınır kapısı")

        for query, expected_id in (
            ("İstanbul", "city-ist"),
            ("istanbul", "city-ist"),
            ("İSTANBUL", "city-ist"),
            ("I\u0307stanbul", "city-ist"),
            ("ŞEHİR", "city-sehir"),
            ("şehir", "city-sehir"),
            ("Şehir", "city-sehir"),
            ("S\u0327EHI\u0307R", "city-sehir"),
            ("IĞDIR", "city-igdir"),
            ("ığdır", "city-igdir"),
            ("Iğdır", "city-igdir"),
            ("IG\u0306DIR", "city-igdir"),
        ):
            with self.subTest(query=query):
                hits = self._search_both_paths(query)
                self.assertEqual([h["entry_id"] for h in hits], [expected_id])
                self.assertEqual(hits[0]["advisory_rank"], 1)

    def test_nfd_and_nfc_stored_entries_match_and_preserve_original_text(self) -> None:
        nfd_istanbul = unicodedata.normalize("NFD", "İstanbul")
        nfd_sehir = unicodedata.normalize("NFD", "ŞEHİR")
        nfd_igdir = unicodedata.normalize("NFD", "IĞDIR")
        self.assertIn("\u0307", nfd_istanbul)

        raw_value = f"Rota: {nfd_istanbul} -> {nfd_sehir} -> {nfd_igdir}"
        self._save("nfd-route", raw_value)

        # Stored value must remain completely unmodified.
        stored = self.engine.get_memory("workspace", "nfd-route", project_path=self.project)
        self.assertEqual(stored["value"], raw_value)

        for query in ("İstanbul", "istanbul", "şehir", "ŞEHİR", "ığdır", "IĞDIR"):
            with self.subTest(query=query):
                hits = self._search_both_paths(query)
                self.assertEqual([h["entry_id"] for h in hits], ["nfd-route"])
                self.assertEqual(hits[0]["snippet"], raw_value)

    def test_snippet_window_includes_matched_turkish_term_in_long_entries(self) -> None:
        prefix = "başlangıç metni " * 30  # ~480 chars, well beyond default 240-char snippet window
        suffix = " kapanış notu " * 20
        cases = (
            ("long-ist", prefix + "İstanbul" + suffix, "istanbul", "İstanbul"),
            ("long-nfd-ist", prefix + "I\u0307stanbul" + suffix, "istanbul", "I\u0307stanbul"),
            ("long-sehir", prefix + "ŞEHİR" + suffix, "şehir", "ŞEHİR"),
            ("long-igdir", prefix + "IĞDIR" + suffix, "ığdır", "IĞDIR"),
            ("long-igdir-lower", prefix + "ığdır" + suffix, "IĞDIR", "ığdır"),
        )
        for entry_id, body, query, expected_substr in cases:
            with self.subTest(entry_id=entry_id, query=query):
                self._save(entry_id, body)
                hits = self._search_both_paths(query)
                hit = next(h for h in hits if h["entry_id"] == entry_id)
                self.assertIn(expected_substr, hit["snippet"])

    def test_english_technical_terms_and_distinct_turkish_letters_preserved(self) -> None:
        self._save("tech", "ID API SQLite FTS5 token_budget")
        self._save("tr-dotless-i", "kır bahçesi")
        self._save("tr-dotted-i", "kir lekesi")
        self._save("tr-s-cedilla", "şaka yapıldı")
        self._save("tr-s-plain", "saka kuşu")
        self._save("tr-g-breve", "dağ yolu")
        self._save("tr-g-plain", "dag grafiği")
        self._save("tr-u-umlaut", "gül bahçesi")
        self._save("tr-u-plain", "gul kodu")
        self._save("tr-o-umlaut", "göl kenarı")
        self._save("tr-o-plain", "gol attı")
        self._save("tr-c-cedilla", "çam ağacı")
        self._save("tr-c-plain", "cam şişe")

        # English technical terms remain searchable case-insensitively and without double-ranking.
        for query in ("ID", "id", "API", "api", "SQLite", "sqlite", "SQLITE", "FTS5", "fts5"):
            with self.subTest(english_query=query):
                hits = self._search_both_paths(query)
                self.assertEqual([h["entry_id"] for h in hits], ["tech"])
                self.assertEqual(hits[0]["advisory_rank"], 1)

        # token_budget (underscore splits into two tokens, matching existing behavior)
        hits = self._search_both_paths("token budget")
        self.assertEqual([h["entry_id"] for h in hits], ["tech"])

        # Distinct Turkish letters must NOT be conflated.
        distinct_pairs = (
            ("kır", "tr-dotless-i", "tr-dotted-i"),
            ("kir", "tr-dotted-i", "tr-dotless-i"),
            ("şaka", "tr-s-cedilla", "tr-s-plain"),
            ("saka", "tr-s-plain", "tr-s-cedilla"),
            ("dağ", "tr-g-breve", "tr-g-plain"),
            ("dag", "tr-g-plain", "tr-g-breve"),
            ("gül", "tr-u-umlaut", "tr-u-plain"),
            ("gul", "tr-u-plain", "tr-u-umlaut"),
            ("göl", "tr-o-umlaut", "tr-o-plain"),
            ("gol", "tr-o-plain", "tr-o-umlaut"),
            ("çam", "tr-c-cedilla", "tr-c-plain"),
            ("cam", "tr-c-plain", "tr-c-cedilla"),
        )
        for query, must_match, must_not_match in distinct_pairs:
            with self.subTest(turkish_distinct=query):
                hits = self._search_both_paths(query)
                ids = [h["entry_id"] for h in hits]
                self.assertIn(must_match, ids)
                self.assertNotIn(must_not_match, ids)


class TechnicalRedactionAccuracyTests(unittest.TestCase):
    def test_harmless_technical_assignments_preserved_in_raw_text(self) -> None:
        samples = (
            "CREATE VIRTUAL TABLE t USING fts5(words, tokenize='ascii')",
            'CREATE VIRTUAL TABLE t USING fts5(words, tokenize="unicode61")',
            "tokenize='porter'",
            "max_tokens=4096",
            "token_budget: 3000",
            "tokenizer=bpe",
            'tokenizer="cl100k_base"',
            "prompt_tokens=120",
            "completion_tokens=45",
            "total_tokens=165",
            "context_tokens=8192",
            "max_tokens=4096, prompt_tokens=120, completion_tokens=45, total_tokens=165, context_tokens=8192",
            json.dumps({"token_budget": 3000, "max_tokens": 4096, "tokenizer": "bpe", "tokenize": "ascii"}),
        )
        for sample in samples:
            with self.subTest(sample=sample):
                out = redact_secrets(sample)
                self.assertEqual(out, sample)
                self.assertEqual(redact_secrets(out), out)

    def test_synthetic_secrets_on_technical_keys_still_redacted(self) -> None:
        cases = (
            ("max_tokens=sk-live-secret1234567890abcdef", "sk-live-secret1234567890abcdef"),
            ("token_budget=ghp_1234567890abcdefghijklmnop", "ghp_1234567890abcdefghijklmnop"),
            ("tokenizer=Bearer eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxMjM0NTY3ODkwIn0.abcdefghijkl", "eyJhbGciOiJIUzI1NiJ9"),
            ("max_tokens=supersecretvalue12345", "supersecretvalue12345"),
            ("token_budget: opaque_secret_val", "opaque_secret_val"),
            ("tokenizer=custom_secret_token", "custom_secret_token"),
            ("tokenize='not_a_known_tokenizer'", "not_a_known_tokenizer"),
            ("tokenize='ascii", "ascii"),  # unclosed quote fails closed
            ("max_tokens=12345678901234567890", "12345678901234567890"),  # oversized numeric fails closed
            ("prompt_tokens=abc123", "abc123"),
        )
        for sample, forbidden in cases:
            with self.subTest(sample=sample):
                out = redact_secrets(sample)
                self.assertNotIn(forbidden, out)
                self.assertIn("[REDACTED", out)
                self.assertEqual(redact_secrets(out), out)

    def test_secret_keys_with_harmless_looking_values_still_redacted(self) -> None:
        cases = (
            ("access_token=4096", "4096"),
            ("api_token=bpe", "bpe"),
            ("auth_token=supersecretvalue12345", "supersecretvalue12345"),
            ("auth_token=4096", "4096"),
            ("refresh_tokens=4096", "4096"),
            ("secret_tokens=120", "120"),
            ("session_tokens=8192", "8192"),
            ("token=4096", "4096"),
            ("token=bpe", "bpe"),
        )
        for sample, forbidden in cases:
            with self.subTest(sample=sample):
                out = redact_secrets(sample)
                self.assertNotIn(forbidden, out)
                self.assertIn("[REDACTED]", out)
                self.assertEqual(redact_secrets(out), out)

    def test_structured_council_memory_and_checkpoint_transport(self) -> None:
        payload = {
            "report": "FTS5 uses tokenize='ascii', max_tokens=4096, token_budget: 3000, tokenizer=bpe",
            "token_budget": 3000,
            "max_tokens": 4096,
            "prompt_tokens": 120,
            "completion_tokens": 45,
            "total_tokens": 165,
            "context_tokens": 8192,
            "tokenizer": "bpe",
            "tokenize": "unicode61",
            "access_token": 4096,
            "api_token": "bpe",
            "auth_token": "supersecretvalue12345",
        }
        redacted = redact_data(payload)
        self.assertEqual(redacted["report"], payload["report"])
        self.assertEqual(redacted["token_budget"], 3000)
        self.assertEqual(redacted["max_tokens"], 4096)
        self.assertEqual(redacted["prompt_tokens"], 120)
        self.assertEqual(redacted["completion_tokens"], 45)
        self.assertEqual(redacted["total_tokens"], 165)
        self.assertEqual(redacted["context_tokens"], 8192)
        self.assertEqual(redacted["tokenizer"], "bpe")
        self.assertEqual(redacted["tokenize"], "unicode61")
        # Secret fields still fail closed.
        self.assertEqual(redacted["access_token"], "[REDACTED]")
        self.assertEqual(redacted["api_token"], "[REDACTED]")
        self.assertEqual(redacted["auth_token"], "[REDACTED]")

        # Ambiguous/secret values on technical keys inside structured data still redact.
        unsafe_structured = redact_data({
            "token_budget": "ghp_1234567890abcdefghijklmnop",
            "token_budget_str_secret": "not-checked-here",
            "max_tokens": "sk-live-secret1234567890abcdef",
            "tokenizer": "Bearer eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxMjM0NTY3ODkwIn0.abcdefghijkl",
        })
        self.assertEqual(unsafe_structured["token_budget"], "[REDACTED]")
        self.assertNotIn("sk-live-secret", unsafe_structured["max_tokens"])
        self.assertNotIn("eyJhbGciOiJIUzI1NiJ9", unsafe_structured["tokenizer"])
        self.assertEqual(redact_data({"token_budget": True})["token_budget"], "[REDACTED]")
        self.assertEqual(redact_data({"token_budget": "opaque_secret"})["token_budget"], "[REDACTED]")

        # Persisted text (logs/errors/checkpoints) preserves technical values while redacting adjacent secrets.
        mixed = "Config max_tokens=4096 tokenize='ascii' token_budget: 3000 api_token=bpe"
        sanitized = sanitize_persisted_text(mixed)
        self.assertEqual(sanitized, "Config max_tokens=4096 tokenize='ascii' token_budget: 3000 api_token=[REDACTED]")

        # End-to-end workspace memory & checkpoint search transport.
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        paths = resolve_paths(root / "private")
        adapter = FakeAdapter("fixture")
        engine = OksokoEngine(
            paths=paths,
            registry=AdapterRegistry([adapter]),
            config=GlobalConfig(allowed_providers=[adapter.name], max_retries=0),
        )
        proj = root / "proj"
        proj.mkdir()
        project_id = engine.init_project(proj, workspace_type=WorkspaceType.RESEARCH).project_id
        engine.set_memory("workspace", "token_budget", "3000", project_path=proj)
        lease = engine.store.create_director_session(project_id, adapter.name, Mode.SOLO)
        checkpoint = CheckpointRecord(
            checkpoint_id="cp-tech",
            project_id=project_id,
            session_id=lease.session_id,
            task_id=None,
            director_provider=adapter.name,
            workers=[],
            summary="Council report: tokenize='ascii', max_tokens=4096, token_budget: 3000, tokenizer=bpe",
            completed_items=[],
            pending_items=[],
            decisions=[],
            test_evidence=[],
            failed_attempts=[],
            open_issues=[],
            next_step="",
            git_snapshot={},
            created_at=utc_now_iso(),
        )
        engine.store.save_checkpoint(
            checkpoint,
            expected_session_id=lease.session_id,
            expected_fencing_token=lease.fencing_token,
        )
        budget_hits = engine.search_memory("3000", project_path=proj)
        by_id = {h["entry_id"]: h for h in budget_hits}
        self.assertIn("token_budget", by_id)
        self.assertEqual(by_id["token_budget"]["snippet"], "3000")
        self.assertIn("checkpoint:cp-tech", by_id)
        self.assertIn("tokenize='ascii'", by_id["checkpoint:cp-tech"]["snippet"])
        self.assertIn("max_tokens=4096", by_id["checkpoint:cp-tech"]["snippet"])
        self.assertIn("tokenizer=bpe", by_id["checkpoint:cp-tech"]["snippet"])


if __name__ == "__main__":
    unittest.main()
