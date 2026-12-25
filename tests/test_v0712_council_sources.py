"""Synthetic Codex terminal events for Council source review."""

import json
import unittest
from unittest.mock import patch
from test_v072_codex_evidence import _proc
from hashlib import sha256

from oksoko.adapters.codex import CodexAdapter, CodexTurnEvidence


def turn(command=None, *, status="completed", rc=0, stdout="fixture row\n", post_terminal=False):
    observer = CodexTurnEvidence()

    def event(kind, **fields):
        observer.feed(json.dumps({"type": kind, **fields}))

    event("thread.started", thread_id="synthetic")
    event("turn.started")
    if post_terminal:
        event("turn.completed", usage={"input_tokens": 1, "output_tokens": 1})
    if command is not None:
        event("item.completed", item={"id": "read", "type": "command_execution", "command": command,
                                     "status": status, "exit_code": rc, "aggregated_output": stdout})
    event("item.completed", item={"id": "report", "type": "agent_message", "text": "Fixture review."})
    if not post_terminal:
        event("turn.completed", usage={"input_tokens": 1, "output_tokens": 1})
    return observer


class CouncilSourceObserverTests(unittest.TestCase):
    def test_successful_native_read_retains_only_content_and_path_digests(self):
        observer = turn("/bin/bash -lc 'cat -- docs/example.txt'")
        self.assertEqual(observer.result(), (True, None))
        receipt, = observer.output_summary(4096).metadata.get("source_reads", [])
        self.assertEqual(receipt.path_sha256, sha256(b"docs/example.txt").hexdigest())
        self.assertEqual(receipt.content_sha256, sha256(b"fixture row\n").hexdigest())
        self.assertNotIn("fixture row", repr(receipt))
        self.assertNotIn("docs/example", repr(receipt))

    def test_adapter_preserves_only_successful_terminal_source_evidence(self):
        item = {"type": "item.completed",
                "item": {"id": "source", "type": "command_execution", "command": "cat -- docs/example.txt",
                         "status": "completed", "exit_code": 0, "aggregated_output": "fixture row\n"}}
        final = {"type": "turn.completed", "usage": {"input_tokens": 4, "output_tokens": 4}}
        records = "\n".join(map(json.dumps, (item, final)))
        direct = CodexAdapter().parse_output(_proc(records))
        self.assertTrue(direct.ok)
        proof, = direct.raw_metadata["source_reads"]
        self.assertEqual(proof.content_sha256, sha256(b"fixture row\n").hexdigest())
        observer = turn("cat -- docs/example.txt")
        streamed = CodexAdapter().parse_output(_proc("", stdout_validation=observer.result(),
                                                    stdout_json=observer.output_summary(4096)))
        self.assertEqual(streamed.raw_metadata["source_reads"], (proof,))
        unsuccessful = CodexAdapter().parse_output(_proc(records, returncode=1))
        self.assertFalse(unsuccessful.ok)
        self.assertNotIn("source_reads", unsuccessful.raw_metadata)

    def test_successful_terminal_process_does_not_make_a_read(self):
        cases = [turn(), turn("cat -- docs/example.txt", status="failed", rc=1),
                 turn("cat -- docs/example.txt", status="in_progress"),
                 turn("cat -- docs/example.txt", post_terminal=True), turn("cat -- ../../auth.json"),
                 turn("cat -- .ssh/config"), turn("cat -- nested/.env/child"),
                 turn("cat -- docs/example.txt; true"), turn("cat -- docs/example.txt | echo other")]
        for observer in cases:
            with self.subTest(observer=observer):
                self.assertTrue(observer.result()[0])
                self.assertFalse(observer.output_summary(4096).metadata.get("source_reads"))


class SourceBindingTests(unittest.TestCase):
    def test_source_path_cannot_select_a_child_of_a_protected_directory(self):
        from oksoko.council_sources import source_paths

        for path in (".ssh/config", "docs/.env/staged", "docs/.git/config", "fixtures/.claude/settings.json"):
            with self.subTest(path=path), self.assertRaises(ValueError):
                source_paths(f"Source files: {path}")


    def test_wrong_attempt_commit_project_scope_and_report_basis_fail_closed(self):
        from oksoko.council_sources import source_review

        path = "docs/example.txt"
        output = json.dumps({"type": "SOURCE_REVIEW", "path": path, "observation": "The row records the result."})
        sources = {path: sha256(b"fixture row\n").hexdigest()}
        proof = turn(f"cat -- {path}").output_summary(4096).metadata["source_reads"]
        binding = dict(project="project", commit="base", task="task", attempt="attempt")
        context = dict(project_id="project", base_commit="base", task_id="task", attempt_id="attempt", scope="read_only")
        self.assertEqual(source_review(sources, output, proof, context, **binding)["status"], "verified")
        for each in context:
            with self.subTest(field=each):
                result = source_review(sources, output, proof, context | {each: "other"}, **binding)
                self.assertEqual(result["status"], "unverified")
        wrong_blob = turn(f"cat -- {path}", stdout="wrong file\n").output_summary(4096).metadata["source_reads"]
        self.assertEqual(source_review(sources, output, wrong_blob, context, **binding)["status"], "unverified")
        wrong_path = turn("cat -- other.txt").output_summary(4096).metadata["source_reads"]
        self.assertEqual(source_review(sources, output, wrong_path, context, **binding)["status"], "unverified")
        result = source_review(sources, "Ordinary model prose", proof, context, **binding)
        self.assertEqual(result["sources"][path], "read_without_report_reference")


    def test_verified_read_with_extra_report_field_still_requires_a_valid_reference(self):
        from oksoko.council_sources import source_review

        path = "sample.txt"
        body = "The synthetic release fixture records three amber lanterns.\n"
        sources = {path: sha256(body.encode()).hexdigest()}
        receipt = turn(f"cat -- {path}", stdout=body).output_summary(4096).metadata["source_reads"]
        binding = {"project": "fixture", "commit": "base", "task": "task", "attempt": "attempt"}
        context = {"project_id": "fixture", "base_commit": "base", "task_id": "task", "attempt_id": "attempt",
                   "scope": "read_only"}
        reference = {"type": "SOURCE_REVIEW", "path": path, "observation": "The fixture records 3 lanterns."}
        extra = source_review(sources, json.dumps({**reference, "object_count": 3}), receipt, context, **binding)
        self.assertTrue(extra["observed_read"])
        self.assertEqual(extra["sources"], {path: "read_without_report_reference"})
        valid = source_review(sources, json.dumps(reference), receipt, context, **binding)
        self.assertEqual(valid["sources"], {path: "verified"})


from test_v068_council_command import CouncilCommandCase


class SourceCouncilTests(CouncilCommandCase):
    def test_source_declaration_is_frozen_and_incapable_member_stops_the_roster(self):
        from oksoko.council import Council, council_outcome

        self.alpha.supports_source_read_receipt = True
        council = Council(self.engine, self.repo)
        for declaration in ("  Source files: solution.txt", "Source files \t: solution.txt"):
            with self.subTest(declaration=declaration):
                run = council.run("Review.\n" + declaration, members=["alpha", "beta"], chair="alpha")
                self.assertEqual(run["stop_code"], "source_receipt_unsupported")
                self.assertEqual(run["source_paths"], ["solution.txt"])
                self.assertEqual(run["skipped"][0]["provider"], "beta")
                self.assertFalse(council_outcome(run)["complete"])
                self.assertTrue(all(not member.get("task_id") for member in run["members"]))
                self.assertEqual(council.read(run["id"])["source_paths"], ["solution.txt"])

    def test_every_reader_must_be_admitted_before_the_first_one_starts(self):
        from oksoko.council import Council

        council = Council(self.engine, self.repo)
        for adapter in (self.alpha, self.beta, self.gamma):
            adapter.supports_source_read_receipt = True
        admit = Council._eligible

        def without_gamma(council, names, **kwargs):
            roster, denied = admit(council, names, **kwargs)
            return [name for name in roster if name != "gamma"], denied | {"gamma": ("quota_wait", "No quota is left.")}

        with patch.object(Council, "_eligible", without_gamma):
            run = council.run("Source files: solution.txt\nReview the fixture.", members=["alpha", "beta", "gamma"])
        self.assertEqual((run["status"], run["stop_code"]), ("stopped", "source_review_incomplete"))
        self.assertIn("gamma", run["reason"])
        self.assertEqual([entry["provider"] for entry in run["skipped"]], ["gamma"])
        self.assertEqual((self.alpha.calls, self.beta.calls), ([], []))
        council.retry(run["id"])  # All of them can start now.
        self.assertEqual([len(adapter.calls) for adapter in (self.alpha, self.beta, self.gamma)], [1, 1, 1])

    def test_a_chair_from_outside_the_roster_needs_no_receipt(self):
        from oksoko.council import Council

        for adapter in (self.alpha, self.beta):
            adapter.supports_source_read_receipt = True
        self.gamma.source_receipt_min_version = (999, 0, 0)
        council = Council(self.engine, self.repo)
        for chair, reader in (("gamma", False), ("alpha", True)):
            with self.subTest(chair=chair), patch.object(council, "_eligible", wraps=council._eligible) as admit, \
                    patch.object(council, "_plan_selection", wraps=council._plan_selection) as select:
                run = council.run("Source files: solution.txt\nReview the fixture.", members=["alpha", "beta"], chair=chair)
                self.assertEqual(run["stop_code"], "source_review_incomplete", run.get("reason"))
                self.assertEqual(admit.call_args_list[0].args, ([chair],))
                self.assertIs(admit.call_args_list[0].kwargs["receipts"], reader)
                self.assertEqual([call.kwargs["receipts"] for call in select.call_args_list], [True, True, reader])
                self.assertEqual(run["skipped"], [])

    def test_malformed_source_declarations_raise_before_dispatch(self):
        from oksoko.council import Council

        council = Council(self.engine, self.repo)
        for declaration in ("Source files:", "Source files = solution.txt",
                            "Source files: solution.txt\n  Source files : solution.txt"):
            with self.subTest(declaration=declaration), self.assertRaisesRegex(ValueError, "Source files"):
                council.run("Review.\n" + declaration, members=["alpha", "beta"])

    def test_pinned_source_accepts_exact_byte_limit(self):
        from oksoko.council_sources import pinned_sources

        path = self.repo / "size.txt"
        for size in (65536, 65537):
            path.write_bytes(b"x" * size)
            self.git("add", "size.txt")
            self.git("commit", "-m", str(size))
            commit = self.git("rev-parse", "HEAD").decode().strip()
            if size == 65536:
                self.assertIn("size.txt", pinned_sources(self.repo, commit, ["size.txt"], ()))
            else:
                with self.assertRaisesRegex(ValueError, "bounded"):
                    pinned_sources(self.repo, commit, ["size.txt"], ())

    def test_unverified_success_is_preserved_and_stops_before_chair(self):
        from oksoko.adapters.fake import FakeScriptStep
        from oksoko.council import Council, council_outcome

        for adapter in (self.alpha, self.beta):
            adapter.supports_source_read_receipt = True
            adapter.enqueue(FakeScriptStep(stdout="Review text retained for the operator."))
        council = Council(self.engine, self.repo)
        run = council.run("Source files: solution.txt\nReview the fixture.", members=["alpha", "beta"])
        self.assertEqual(run["stop_code"], "source_review_incomplete", run.get("reason"))
        self.assertEqual(len(run["round_reports"]["1"]), 2)
        for member in run["round_members"]["1"]:
            self.assertEqual(member["process_completion"], "verified")
            self.assertEqual(member["source_review"]["sources"], {"solution.txt": "unverified"})
        self.assertFalse(council_outcome(run)["complete"])
        self.assertTrue(all("Review text retained" in report["report"] for report in council.read(run["id"], show=True)["reports"]))

    def test_pinned_attempt_receipts_allow_review_and_synthesis(self):
        from dataclasses import replace
        from oksoko.adapters.fake import FakeScriptStep
        from oksoko.council import Council, council_outcome

        def observed(original_parser):
            def parse_output(process, *args, **kwargs):
                result = original_parser(process, *args, **kwargs)
                if result.ok and "SOURCE_REVIEW" in result.output_text:
                    proof = turn("cat -- solution.txt", stdout="original\n").output_summary(4096).metadata["source_reads"]
                    return replace(result, raw_metadata={**result.raw_metadata, "source_reads": proof})
                return result
            return parse_output

        review = json.dumps({"type": "SOURCE_REVIEW", "path": "solution.txt", "observation": "Original fixture."})
        for adapter in (self.alpha, self.beta):
            adapter.supports_source_read_receipt = True
            adapter.enqueue(FakeScriptStep(stdout=review))
            self.enterContext(patch.object(adapter, "parse_output", side_effect=observed(adapter.parse_output)))
        self.alpha.enqueue(FakeScriptStep(stdout='{"id":"alpha:SEG-1","disposition":"accepted"}\n'
                                                 '{"id":"beta:SEG-1","disposition":"accepted"}'))
        council = Council(self.engine, self.repo)
        run = council.run("Source files: solution.txt\nReview the fixture.", members=["alpha", "beta"], chair="alpha")
        self.assertTrue(council_outcome(council.read(run["id"]))["complete"], run.get("reason"))
        self.assertTrue(all(member["source_review"]["status"] == "verified" for member in run["members"]))
        for adapter in (self.alpha, self.beta):
            prompt = adapter.calls[0].prompt
            self.assertIn("exactly these three keys: type, path, and observation", prompt)
            self.assertIn("Put counts and other details in the observation string.", prompt)
            self.assertIn("Do not add JSON keys.", prompt)
