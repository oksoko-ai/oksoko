"""Offline regressions for the v0.7.6 council clarification, registration and split fixes."""

import json
import os
import subprocess
import unittest
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

from oksoko.adapters.fake import FakeScriptStep
from oksoko.config import update_global_config
from oksoko.core import PolicyViolationError, SubtaskSpec
from oksoko.council import Council, council_outcome
from oksoko.council_claims import build_children, digest, split_fingerprint, split_source_issues
from oksoko.fleets import FleetMember
from oksoko.models import Mode, PermissionScope, RoutingPolicy, TaskStatus
from test_v068_council_command import CouncilCommandCase
from test_v075_opencode_feat03 import A, B, UNAVAILABLE, OpenCodeFixture
import test_v076_council_claims as claims
from test_v076_council_claims import PARENT, REPORT, halves

FIRST, SECOND = PARENT + "#C1", PARENT + "#C2"


class SplitSourceHelperTests(unittest.TestCase):
    def tracking(self):
        tracking = {PARENT: dict(source="alpha", span=[0, len(REPORT)], delivered=True, packets=[1],
                                 disposition="unresolved")}
        tracking.update(build_children(tracking, PARENT, halves(REPORT), REPORT))
        tracking[PARENT].update(disposition="split", children=[FIRST, SECOND])
        return tracking

    def test_children_must_match_hashes_and_cover_all_parent_text(self):
        tracking = self.tracking()
        self.assertEqual(split_source_issues(tracking, {PARENT: REPORT}), {})
        start, end = tracking[SECOND]["span"]

        shortened = json.loads(json.dumps(tracking))
        shortened[SECOND]["span"] = [start, end - 6]  # The excerpt hash is left intact.
        self.assertEqual(split_source_issues(shortened, {PARENT: REPORT}),
                         {SECOND: "split_excerpt_changed", PARENT: "split_coverage_lost"})

        rehashed = json.loads(json.dumps(shortened))
        rehashed[SECOND]["excerpt_sha256"] = digest(REPORT[start:end - 6])
        self.assertEqual(split_source_issues(rehashed, {PARENT: REPORT}), {PARENT: "split_coverage_lost"})

        self.assertEqual(split_source_issues(tracking, {PARENT: None}), {PARENT: "split_source_unavailable"})
        self.assertEqual(split_source_issues(tracking, {PARENT: REPORT[:10]}), {PARENT: "split_source_changed"})
        self.assertEqual(split_source_issues(tracking, {PARENT: REPORT.replace("Claim A", "Claim Z")}),
                         {FIRST: "split_excerpt_changed", PARENT: "split_coverage_lost"})

    def test_fingerprint_tracks_spans_and_hashes_but_not_child_decisions(self):
        tracking = self.tracking()
        proof = split_fingerprint(tracking)
        self.assertIsNone(split_fingerprint({PARENT: dict(disposition="accepted")}))
        decided = json.loads(json.dumps(tracking))
        decided[FIRST]["disposition"] = "accepted"
        self.assertEqual(split_fingerprint(decided), proof)
        for key, value in (("span", [0, 3]), ("excerpt_sha256", "0" * 64)):
            with self.subTest(key=key):
                changed = json.loads(json.dumps(tracking))
                changed[SECOND][key] = value
                self.assertNotEqual(split_fingerprint(changed), proof)


class CouncilFixTests(CouncilCommandCase):
    # Reuse the claim fixture helpers without rerunning the claim scenarios.
    run_council, files, calls, spans = (claims.ClaimCouncilTests.run_council, claims.ClaimCouncilTests.files,
                                        claims.ClaimCouncilTests.calls, claims.ClaimCouncilTests.spans)

    def setUp(self):
        super().setUp()
        self.service = Council(self.engine, self.repo)

    def raw_summary(self):
        return json.loads((self.directory / "summary.json").read_text(encoding="utf-8"))

    def write_raw(self, summary):
        self.service._save_summary(self.directory, summary)

    def accept_both_children(self, cid):
        self.service.split(cid, PARENT, self.spans())
        self.service.resolve(cid, FIRST, "accept")
        done = self.service.resolve(cid, SECOND, "reject", rationale="Bounded elsewhere")
        self.assertTrue(council_outcome(done)["complete"])
        self.assertTrue(council_outcome(self.service.read(cid))["complete"])
        return done

    # P2: one clarification can dispatch twice through OpenCode.
    def test_clarification_passes_an_explicit_one_attempt_policy(self):
        cid = self.run_council()["id"]
        self.alpha.enqueue(FakeScriptStep(stdout="Claim B is in retry.py:40."))
        with patch.object(self.engine, "delegate_subtask", wraps=self.engine.delegate_subtask) as dispatch:
            answered = self.service.clarify(cid, PARENT)
        self.assertEqual(answered["clarifications"][PARENT]["status"], "answered")
        self.assertEqual(dispatch.call_count, 1)
        self.assertEqual(dispatch.call_args.kwargs["_council_attempt_limit"], 1)

    def test_review_stages_keep_the_default_attempt_policy(self):
        with patch.object(self.engine, "delegate_subtask", wraps=self.engine.delegate_subtask) as dispatch:
            self.run_council()
        self.assertTrue(dispatch.call_args_list)
        self.assertTrue(all("_council_attempt_limit" not in call.kwargs for call in dispatch.call_args_list))

    # P2: a replacement account can receive the original member's evidence.
    def test_members_record_an_opaque_registration_binding(self):
        result = self.run_council()
        alpha = next(m for m in result["round_members"]["1"] if m["provider"] == "alpha")
        self.assertRegex(alpha["registration_sha256"], r"^[0-9a-f]{64}$")
        self.assertEqual(alpha["registration_sha256"], self.service._registration("alpha"))
        self.assertNotIn(str(self.repo), json.dumps(alpha["registration_sha256"]))

    def test_readded_profile_with_another_config_root_requires_review(self):
        cid = self.run_council()["id"]
        before, saved = self.calls(), (self.directory / "summary.json").read_bytes()
        replacement = self.directory.parent / "replacement-root"
        # Same alias, agent, pool and model; only the registration differs.
        with patch.object(self.alpha, "config_root", replacement, create=True):
            current = self.service._member(FleetMember("alpha"))
            original = next(m for m in self.raw_summary()["round_members"]["1"] if m["provider"] == "alpha")
            for key in ("agent", "effective_quota_pool", "configured_model"):
                self.assertEqual(current[key], original[key])
            with self.assertRaisesRegex(ValueError, "registration is missing or has changed; owner review required"):
                self.service.clarify(cid, PARENT)
        self.assertEqual(self.calls(), before)
        self.assertEqual((self.directory / "summary.json").read_bytes(), saved)

    def test_missing_registration_binding_requires_review(self):
        cid = self.run_council()["id"]
        summary = self.raw_summary()
        for member in summary["round_members"]["1"]:
            member.pop("registration_sha256", None)
        self.write_raw(summary)
        before, saved = self.calls(), (self.directory / "summary.json").read_bytes()
        with self.assertRaisesRegex(ValueError, "owner review required"):
            self.service.clarify(cid, PARENT)
        self.assertEqual(self.calls(), before)
        self.assertEqual((self.directory / "summary.json").read_bytes(), saved)

    def test_launch_verifies_the_binding_again(self):
        cid = self.run_council()["id"]
        before = self.calls()
        original = self.service._registration("alpha")
        checks = []

        def changed_at_launch(name):
            checks.append(name)
            # The planning check sees the original registration; the launch sees a replacement.
            return original if len(checks) < 2 else "f" * 64

        with (patch.object(self.service, "_registration", side_effect=changed_at_launch),
              patch.object(self.engine, "delegate_subtask", side_effect=AssertionError("dispatched"))):
            failed = self.service.clarify(cid, PARENT)
        record = failed["clarifications"][PARENT]
        self.assertEqual((record["status"], record["code"]), ("failed", "eligibility_denied"))
        self.assertEqual(self.calls(), before)
        self.assertEqual(failed["finding_tracking"][PARENT]["disposition"], "unresolved")

    # P2: a truncated clarification invalidates existing council coverage.
    def test_truncated_clarification_is_recorded_on_the_clarification_alone(self):
        result = self.run_council()
        cid = result["id"]
        prior = council_outcome(self.service.read(cid))
        self.assertTrue(prior["coverage_complete"])
        self.assertNotIn("incomplete_reports", result)
        self.alpha.enqueue(FakeScriptStep(stdout="large clarification " * 5_000))
        with patch.object(self.engine.runner, "max_output_bytes", 4096):
            failed = self.council("clarify", cid, PARENT, expected=1)
        record = failed["clarifications"][PARENT]
        self.assertEqual((record["status"], record["code"], record["truncated"]),
                         ("failed", "truncated_output", True))
        self.assertNotIn("file", record)
        self.assertNotIn("incomplete_reports", failed)
        self.assertEqual(failed["unresolved_loss"], result["unresolved_loss"])
        self.assertEqual(failed["synthesis_status"], result["synthesis_status"])
        after = council_outcome(self.service.read(cid))
        self.assertEqual(after, prior)
        self.assertNotIn("incomplete_reports", self.raw_summary())

    def test_a_retried_cut_off_review_no_longer_blocks_the_chair(self):
        self.alpha.enqueue(FakeScriptStep(stdout=REPORT))
        self.beta.enqueue(FakeScriptStep(stdout="Finding from beta"))
        self.gamma.enqueue(FakeScriptStep(stdout="large review " * 5_000))
        self.beta.enqueue(FakeScriptStep(stdout="# Synthesis"))
        with patch.object(self.engine.runner, "max_output_bytes", 4096):
            result = self.service.run("Review", members=["alpha", "beta", "gamma"], chair="beta")
        self.directory = Path(result["directory"])
        self.assertEqual(result["incomplete_reports"], ["gamma"])
        saved = []
        store = self.service._save_summary

        def observe(directory, summary):
            store(directory, summary)
            recorded = any(row["provider"] == "gamma" for row in summary["round_reports"]["1"])
            saved.append((recorded, "gamma" in summary.get("incomplete_reports", ())))

        self.gamma.enqueue(FakeScriptStep(stdout="Finding from gamma"))
        with patch.object(self.service, "_save_summary", observe):
            retried = self.service.retry(result["id"])
        # Every saved state either still names the missing report or already holds the complete one.
        self.assertEqual(set(saved), {(False, True), (True, False)})
        self.assertEqual(retried["incomplete_reports"], [])
        # These are the member conditions that the chair continuation checks first.
        saved = self.service.read(result["id"])
        self.assertTrue(council_outcome(dict(saved, chair_continuation=None))["participation_complete"])
        self.assertFalse(saved["incomplete_reports"])

    def test_a_cut_off_answer_of_the_chair_names_no_incomplete_review(self):
        self.alpha.enqueue(FakeScriptStep(stdout=REPORT))
        self.beta.enqueue(FakeScriptStep(stdout="Finding from beta"))
        self.beta.enqueue(FakeScriptStep(stdout="large synthesis " * 5_000))
        with patch.object(self.engine.runner, "max_output_bytes", 4096):
            result = self.service.run("Review", members=["alpha", "beta"], chair="beta")
        self.assertNotIn("incomplete_reports", result)
        self.assertEqual((result["status"], result["chair_continuation"], result["unresolved_loss"]),
                         ("stopped", "delivery_uncertain", True))
        self.directory = Path(result["directory"])
        before = self.calls()
        resumed = self.service.retry(result["id"], resume_chair=True)
        # The hold names the answer of the chair and not the reviewers, whose reports are complete.
        self.assertEqual(resumed["chair_continuation"], "receipt_unverified")
        self.assertEqual(self.calls(), before)
        self.assertFalse(council_outcome(resumed)["coverage_complete"])

    # P2: a split can still count as complete after losing evidence.
    def test_shortened_child_span_with_intact_hash_is_not_complete(self):
        cid = self.run_council()["id"]
        self.accept_both_children(cid)
        self.assertNotIn("split_sources_verified", self.raw_summary())
        summary = self.raw_summary()
        start, end = summary["finding_tracking"][SECOND]["span"]
        summary["finding_tracking"][SECOND]["span"] = [start, end - 6]
        self.write_raw(summary)
        # Without a read-time verification, saved split decisions never count.
        self.assertFalse(council_outcome(self.raw_summary())["decisions_complete"])
        damaged = self.service.read(cid)
        self.assertEqual(damaged["split_issues"], {SECOND: "split_excerpt_changed", PARENT: "split_coverage_lost"})
        outcome = council_outcome(damaged)
        self.assertFalse(outcome["decisions_complete"])
        self.assertFalse(outcome["complete"])
        status = self.council("status", cid)
        self.assertFalse(status["outcome"]["complete"])
        with self.assertRaisesRegex(ValueError, "split lineage is invalid"):
            self.service.resolve(cid, SECOND, "accept")

    def test_rehashed_shorter_span_still_loses_coverage(self):
        cid = self.run_council()["id"]
        self.accept_both_children(cid)
        summary = self.raw_summary()
        start, end = summary["finding_tracking"][SECOND]["span"]
        summary["finding_tracking"][SECOND].update(span=[start, end - 6],
                                                   excerpt_sha256=digest(self.text[start:end - 6]))
        self.write_raw(summary)
        damaged = self.service.read(cid)
        self.assertEqual(damaged["split_issues"], {PARENT: "split_coverage_lost"})
        self.assertFalse(council_outcome(damaged)["complete"])

    def test_changed_source_report_breaks_split_completion(self):
        cid = self.run_council()["id"]
        self.accept_both_children(cid)
        (self.directory / "review-1.md").write_text(REPORT.replace("Claim A", "Claim Z"), encoding="utf-8")
        damaged = self.service.read(cid)
        self.assertEqual(damaged["split_issues"], {PARENT: "split_source_unavailable"})
        self.assertFalse(council_outcome(damaged)["complete"])


@unittest.skipUnless(os.name == "posix", "Managed process fixture uses POSIX executable scripts")
class OpenCodeAttemptPolicyTests(OpenCodeFixture):
    def setUp(self):
        super().setUp()
        self.project = self.root / "project"
        self.project.mkdir()
        for argv in (["init", "-q"], ["-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid",
                                    "commit", "-qm", "Base", "--allow-empty"]):
            subprocess.run(["git", *argv], cwd=self.project, check=True, capture_output=True)
        self.record = self.engine.init_project(self.project, allowed_providers=["opencode"],
                                               routing_policy=RoutingPolicy.AUTO)
        # The first free model fails early as unavailable; any second model would succeed.
        self.binary.write_text(
            "#!/bin/sh\n"
            'while [ "$1" != "--model" ]; do [ "$#" -gt 0 ] || exit 2; shift; done\n'
            f'if [ "$2" = "{A}" ]; then printf \'%s\\n\' \'{UNAVAILABLE}\'; exit 1; fi\n'
            "printf '%s\\n' '{\"type\":\"result\",\"result\":\"Done\"}'\n"
        )
        update_global_config(self.engine.paths, lambda config: replace(config, opencode_model=A))

    def dispatch(self, key, **kwargs):
        session = self.engine.store.create_director_session(
            self.record.project_id, "council", Mode.TEAM, permission_scope=PermissionScope.READ_ONLY,
        )
        try:
            return self.engine.delegate_subtask(
                project_path=self.project, parent_session_id=session.session_id,
                parent_fencing_token=session.fencing_token, parent_task_id=None,
                spec=SubtaskSpec("Clarify the claim", provider="opencode",
                                 permission_scope=PermissionScope.READ_ONLY, timeout_seconds=10,
                                 idempotency_key=key),
                _council_stage=True, **kwargs,
            )
        finally:
            self.engine._release_session(session.session_id, "completed")

    def models(self, result):
        return [row["model"] for row in self.engine.store.list_attempts(result["task_id"])]

    def test_default_council_stage_still_falls_back_to_a_second_free_model(self):
        result = self.dispatch("council:default")
        self.assertEqual(result["status"], TaskStatus.SUCCEEDED.value)
        self.assertEqual(len(self.models(result)), 2)

    def test_one_attempt_policy_blocks_the_free_model_fallback(self):
        result = self.dispatch("council:one-shot", _council_attempt_limit=1)
        self.assertNotEqual(result["status"], TaskStatus.SUCCEEDED.value)
        self.assertEqual(len(self.engine.store.list_attempts(result["task_id"])), 1)
        self.assertEqual([row["model"] for row in self.history.read()], [A])
        self.assertNotIn(B, [row["model"] for row in self.history.read()])

    def test_invalid_attempt_policies_fail_closed(self):
        for value in (0, -1, True, 1.0, "1"):
            with self.subTest(value=value), self.assertRaisesRegex(PolicyViolationError, "attempt policy"):
                self.dispatch(f"council:bad-{value!r}", _council_attempt_limit=value)
        session = self.engine.store.create_director_session(
            self.record.project_id, "council", Mode.TEAM, permission_scope=PermissionScope.READ_ONLY,
        )
        with self.assertRaisesRegex(PolicyViolationError, "attempt policy"):
            self.engine.delegate_subtask(
                project_path=self.project, parent_session_id=session.session_id,
                parent_fencing_token=session.fencing_token, parent_task_id=None,
                spec=SubtaskSpec("Work", provider="opencode", permission_scope=PermissionScope.READ_ONLY),
                _council_attempt_limit=1,
            )
        self.engine._release_session(session.session_id, "completed")


if __name__ == "__main__":
    unittest.main()
