"""Offline regression coverage for council configuration and round recovery."""

import io
import json
from contextlib import redirect_stdout
from dataclasses import replace
from pathlib import Path
from threading import Event
from unittest.mock import patch

from oksoko.adapters.base import RunResult
from oksoko.adapters.fake import FakeScriptStep
from oksoko.cli import main
from oksoko.config import update_global_config
from oksoko.council import Council
from oksoko.models import ErrorKind, PermissionScope
from test_v068_council_command import CouncilCommandCase, quota, round_two_evaluation


class CouncilConfigTests(CouncilCommandCase):
    def test_overrides_provenance_and_deduplicated_pools(self):
        profile = self.engine.registry.get_profile("alpha")
        alias = replace(profile, profile_id="alpha-alias")
        self.engine.registry.register(self.alpha, profile=alias)
        self.engine.init_project(self.repo, allowed_providers=["alpha", "alpha-alias", "beta", "gamma"])
        update_global_config(self.engine.paths, lambda config: replace(config, fleets={"saved": ["alpha@X:low", "beta"]}))
        config_path = self.engine.paths.config_file
        config = config_path.read_bytes()

        result = self.council("run", "Review", "--members", "alpha@fake-model:highest,alpha-alias,beta",
                              "--chair", "gamma@custom-model-v1:low")
        self.assertEqual([m["provider"] for m in result["members"]], ["alpha", "alpha-alias", "beta"])
        first, second, third = result["members"]
        self.assertEqual(first["agent"], second["agent"])
        self.assertEqual(first["effective_quota_pool"], second["effective_quota_pool"])
        self.assertNotEqual(first["effective_quota_pool"], third["effective_quota_pool"])
        self.assertEqual(len(result["quota_pools"]), 2)
        self.assertEqual((self.alpha.calls[0].model, self.alpha.calls[0].effort), ("fake-model", "high"))
        self.assertEqual((self.alpha.calls[1].model, self.alpha.calls[1].effort), (None, None))
        self.assertEqual(first["effort"], {
            "requested": "highest", "mode": "highest", "planned": "high", "sent": "high", "verified": "UNKNOWN",
        })
        self.assertEqual(result["roles"]["chair"]["effort"]["sent"], "low")
        self.assertEqual(self.engine.registry.get_profile("alpha"), profile)
        self.assertEqual(config_path.read_bytes(), config)

    def test_unsupported_explicit_selection_rejects_whole_run_before_launch(self):
        for override in ("alpha@invalid-model", "alpha@fake-model:max"):
            with self.subTest(override=override):
                result = self.council("run", "Review", "--members", override + ",beta,gamma", expected=1)
                self.assertEqual(result["skipped"][0]["code"], "eligibility_denied")
                self.assertFalse(any(adapter.calls for adapter in (self.alpha, self.beta, self.gamma)))

    def test_independent_quorum_requires_both_a_different_family_and_pool(self):
        alpha = self.engine.registry.get_profile("alpha")
        alias = replace(alpha, profile_id="alpha-alias", quota_pool="different-alpha-pool")
        beta = replace(self.engine.registry.get_profile("beta"), quota_pool=alpha.effective_quota_pool)
        self.engine.registry.register(self.alpha, profile=alias)
        self.engine.registry.register(self.beta, profile=beta)
        self.engine.init_project(self.repo, allowed_providers=["alpha", "alpha-alias", "beta", "gamma"])
        for other in ("alpha-alias", "beta"):
            with self.subTest(other=other):
                self.council("run", "Review", "--members", f"alpha,{other}", expected=1)
        self.assertFalse(any(adapter.calls for adapter in (self.alpha, self.beta, self.gamma)))
        result = self.council("run", "Review", "--members", "alpha,gamma")
        self.assertEqual(result["status"], "completed")

    def test_validated_runtime_metadata_is_separate_from_sent_values(self):
        parse = self.alpha.parse_output

        def with_metadata(process):
            return replace(parse(process), raw_metadata={"model": "fake-model-2026", "reasoning_effort": "high"})

        with patch.object(self.alpha, "parse_output", side_effect=with_metadata):
            result = self.council("run", "Review", "--members", "alpha@fake-model:high,beta")
        alpha, beta = result["members"]
        self.assertEqual(alpha["model"]["sent"], "fake-model")
        self.assertEqual(alpha["model"]["verified"], "fake-model-2026")
        self.assertEqual(alpha["effort"]["verified"], "high")
        self.assertEqual(beta["effort"]["verified"], "UNKNOWN")

    def test_reports_have_distinct_failure_codes_and_bounded_diagnostics(self):
        self.alpha.enqueue(FakeScriptStep(stdout=""))
        self.beta.enqueue(FakeScriptStep(returncode=1, stderr="api_key=synthetic-fixture-value\n" + "x" * 2300))
        self.gamma.enqueue(FakeScriptStep(stdout="large " * 10_000))
        with patch.object(self.engine.runner, "max_output_bytes", 4096):
            result = self.council("run", "Review", expected=1)
        skipped = {entry["provider"]: entry for entry in result["skipped"]}
        self.assertEqual({name: item["code"] for name, item in skipped.items()},
                         {"alpha": "missing_report", "beta": "nonzero_exit", "gamma": "truncated_output"})
        self.assertNotIn("synthetic-fixture-value", json.dumps(result))
        self.assertLessEqual(len(skipped["beta"]["diagnostic"]), 512)

    def test_spawn_timeout_and_parse_errors_remain_distinguishable(self):
        parse_beta = self.beta.parse_output
        malformed = RunResult("gamma", False, "", ErrorKind.PROCESS_ERROR,
                              raw_metadata={"parse_error": "Invalid terminal JSON"})
        with (patch.object(self.alpha, "build_command", return_value=["/fixture-missing-executable"]),
              patch.object(self.beta, "parse_output", side_effect=lambda process: parse_beta(
                  replace(process, timed_out=True))),
              patch.object(self.gamma, "parse_output", return_value=malformed)):
            result = self.council("run", "Review", expected=1)
        self.assertEqual({entry["provider"]: entry["code"] for entry in result["skipped"]},
                         {"alpha": "spawn_error", "beta": "timeout", "gamma": "parse_error"})

    def test_cancelled_worker_stops_the_council(self):
        cancel = Event()
        parse = self.alpha.parse_output

        def finish_then_cancel(process):
            cancel.set()
            return parse(process)

        with patch.object(self.alpha, "parse_output", side_effect=finish_then_cancel):
            result = Council(self.engine, self.repo).run("Review", cancel_event=cancel)
        self.assertEqual(result["stop_code"], "cancelled")
        self.assertEqual(result["skipped"][0]["code"], "cancelled")
        self.assertTrue(result["members"][0]["started"])
        self.assertFalse(self.beta.calls or self.gamma.calls)

    def test_retry_preserves_completed_reports_and_marks_synthesis_stale(self):
        self.alpha.enqueue(FakeScriptStep(stdout=""))
        original = self.council("run", "Review", "--members", "alpha@fake-model:medium,beta,gamma")
        directory = Path(original["directory"])
        reports = {path: path.read_bytes() for path in directory.glob("review-*.md")}
        calls = [len(a.calls) for a in (self.alpha, self.beta, self.gamma)]

        result = self.council("retry", original["id"])
        self.assertEqual([len(a.calls) for a in (self.alpha, self.beta, self.gamma)],
                         [calls[0] + 1, calls[1], calls[2]])
        self.assertEqual(self.alpha.calls[-1].effort, "medium")
        self.assertTrue(all(path.read_bytes() == before for path, before in reports.items()))
        self.assertEqual(result["synthesis_status"], "stale")
        self.assertEqual(result["base_commit"], original["base_commit"])
        self.assertEqual(len(result["reviewers"]), 3)
        self.assertNotIn("findings", self.council("show", result["id"]))
        self.assertEqual(self.council("retry", original["id"])["retry_status"], "noop")

    def test_retry_rejects_changed_base_and_saved_report(self):
        self.alpha.enqueue(FakeScriptStep(stdout=""))
        result = self.council("run", "Review")
        directory = Path(result["directory"])
        report = directory / "review-1.md"
        original = report.read_bytes()
        report.write_text("Tampered report", encoding="utf-8")
        self.assertIn("saved council report has changed", self.council("retry", result["id"], expected=1)["error"])
        report.write_bytes(original)
        self.file.write_text("New base\n", encoding="utf-8")
        self.git("commit", "-qam", "Advance review baseline")
        self.assertIn("checkout has changed", self.council("retry", result["id"], expected=1)["error"])
        self.assertEqual(len(self.alpha.calls), 1)

    def test_missing_first_round_report_blocks_writer_even_after_successful_quorum(self):
        self.gamma.enqueue(FakeScriptStep(stdout=""))
        self.alpha.enqueue(FakeScriptStep(stdout="Alpha review"))
        self.alpha.enqueue(FakeScriptStep(
            stdout='{"id":"alpha:SEG-1","disposition":"accepted"}\n{"id":"beta:SEG-1","disposition":"accepted"}',
        ))
        council = Council(self.engine, self.repo)
        original = council.run("Review and fix", fix=True)
        self.assertEqual(original["status"], "stopped")
        self.assertEqual(original["synthesis_status"], "valid")
        self.assertIn("coverage is incomplete", original["reason"])
        result = council.retry(original["id"])
        self.assertEqual(result["deliverable_task_ids"], [])
        self.assertEqual(result["synthesis_status"], "stale")
        self.assertEqual(len(self.alpha.calls), 2)
        self.assertEqual(len(self.gamma.calls), 2)
        self.assertEqual(self.file.read_text(), "original\n")

    def test_retry_does_not_repeat_completed_writer_after_interruption(self):
        # Since 0.7.1 every requested report is required before a writer can start.
        self.gamma.enqueue(FakeScriptStep(stdout="Gamma review"))
        self.alpha.enqueue(FakeScriptStep(stdout="Alpha review"))
        self.alpha.enqueue(FakeScriptStep(
            stdout='{"id": "alpha:SEG-1", "disposition": "accepted"}\n{"id": "beta:SEG-1", "disposition": "accepted"}\n{"id": "gamma:SEG-1", "disposition": "accepted"}',
        ))
        self.alpha.enqueue(FakeScriptStep(write_file=("solution.txt", "Change held for review\n")))
        saved_ids = []
        council = Council(self.engine, self.repo)
        stage = council._stage

        def interrupt_writer(*args):
            result = stage(*args)
            if args[-1] == PermissionScope.WORKSPACE_WRITE:
                raise KeyboardInterrupt
            return result

        with patch.object(council, "_stage", side_effect=interrupt_writer):
            with self.assertRaises(KeyboardInterrupt):
                council.run("Review and fix", fix=True, on_start=saved_ids.append)
        original = council.read(saved_ids[0])
        self.assertEqual(original["deliverable_task_ids"], [])
        delivery = original["roles"]["writer"]["task_id"]
        result = council.retry(saved_ids[0])
        self.assertEqual(result["deliverable_task_ids"], [delivery])
        self.assertEqual(len(self.alpha.calls), 3)
        self.assertEqual(len(self.gamma.calls), 1)
        self.assertEqual(result["retry_status"], "noop")
        self.assertEqual(self.file.read_text(), "original\n")

    def test_round_two_stops_when_a_shared_quota_pool_runs_out(self):
        record = Council._record_review

        def exhaust_after_round_one(council, directory, summary, member, review, save):
            record(council, directory, summary, member, review, save)
            if member["provider"] == "beta" and member["round"] == 1:
                self.beta.set_quota_snapshot(quota("beta", 0))
                self.engine._mark_provider_exhausted("beta", 900, "Fixture quota exhausted")

        with patch.object(Council, "_record_review", exhaust_after_round_one):
            result = self.council("run", "Review", "--members", "alpha,beta", "--rounds", "2", expected=1)
        self.assertEqual((result["phase"], result["stop_code"]), ("round_2", "quota_wait"))
        self.assertEqual(result["skipped"][0]["code"], "quota_wait")
        self.assertEqual(result["round_reports"]["2"], [])
        self.assertEqual([len(self.alpha.calls), len(self.beta.calls)], [1, 1])

    def test_round_two_uses_frozen_round_one_sources_and_records_dissent(self):
        self.alpha.enqueue(FakeScriptStep(stdout="Alpha independent report"))
        self.beta.enqueue(FakeScriptStep(stdout="Beta independent report"))
        self.gamma.enqueue(FakeScriptStep(stdout="Gamma independent report"))
        evaluation = round_two_evaluation("Alpha independent report", "Beta independent report",
                                          "Gamma independent report")
        self.alpha.enqueue(FakeScriptStep(stdout="DISSENT r1-2: Beta overlooks a case.\n" + evaluation))
        self.beta.enqueue(FakeScriptStep(stdout="CHANGED r1-1: Alpha addresses my concern.\n" + evaluation))
        self.gamma.enqueue(FakeScriptStep(stdout=""))
        self.gamma.enqueue(FakeScriptStep(stdout="DISSENT r1-3: I disagree with my earlier review.\n" + evaluation))
        result = self.council("run", "Review", "--rounds", "2", expected=1)
        self.assertEqual(result["stop_code"], "round_2_incomplete")
        self.assertNotIn("Beta independent report", self.alpha.calls[0].prompt)
        self.assertIn("Beta independent report", self.alpha.calls[1].prompt)
        self.assertIn("Alpha independent report", self.beta.calls[1].prompt)
        self.assertNotIn("Beta overlooks a case.", self.beta.calls[1].prompt)
        frozen = result["round_1_snapshot"]
        self.assertEqual(frozen, ["r1-1", "r1-2", "r1-3"])
        second_round = result["round_reports"]["2"]
        self.assertTrue(all(item["accessible_reports"] == frozen for item in second_round))
        self.assertEqual([item["type"] for item in result["decisions"]], ["dissent", "changed"])
        self.assertEqual([item["source"] for item in result["decisions"]], ["r1-2", "r1-1"])
        calls = [len(self.alpha.calls), len(self.beta.calls)]
        retried = self.council("retry", result["id"])
        self.assertEqual(retried["round_1_snapshot"], frozen)
        self.assertEqual(self.gamma.calls[1].prompt, self.gamma.calls[2].prompt)
        self.assertEqual([len(self.alpha.calls), len(self.beta.calls)], calls)
        self.assertEqual(retried["round_reports"]["2"][:2], second_round)
        self.assertEqual(retried["decisions"][-1]["source"], "r1-3")

    def test_round_count_is_strictly_bounded(self):
        council = Council(self.engine, self.repo)
        for rounds in (0, 3, True):
            with self.subTest(rounds=rounds), self.assertRaisesRegex(ValueError, "rounds must be 1 or 2"):
                council.run("Review", rounds=rounds)
        self.assertFalse(any(adapter.calls for adapter in (self.alpha, self.beta, self.gamma)))

    def test_help_lists_configuration_rounds_and_retry(self):
        for args in (["council", "--help"], ["council", "run", "--help"]):
            output = io.StringIO()
            with self.subTest(args=args), redirect_stdout(output), self.assertRaises(SystemExit) as stopped:
                main(args, engine=self.engine)
            self.assertEqual(stopped.exception.code, 0)
            self.assertIn("profile@model:highest", output.getvalue())
            self.assertIn("oksoko council retry", output.getvalue())

    def test_legacy_run_and_read(self):
        council = Council(self.engine, self.repo)
        result = council.run("Review", members=["alpha", "beta"])
        self.assertEqual(result["status"], "completed")
        self.assertEqual([len(self.alpha.calls), len(self.beta.calls)], [2, 1])
        directory = Path(result["directory"])
        legacy = {key: result[key] for key in (
            "id", "status", "phase", "directory", "reviewers", "skipped", "chair", "writer", "auditor",
            "deliverable_task_ids", "findings_task_id",
        )}
        (directory / "summary.json").write_text(json.dumps(legacy), encoding="utf-8")
        self.assertEqual(council.read(result["id"]), legacy)
        self.assertEqual(len(council.read(result["id"], show=True)["reports"]), 2)
