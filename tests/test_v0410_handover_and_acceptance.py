"""Offline, deterministic coverage for live handover execution (P2-10) and acceptance verification (P1-07)."""

from __future__ import annotations

import json
import os
import socket
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from oksoko.acceptance import (
    AcceptanceCriterion, AcceptanceError, run_acceptance_criteria,
)
from oksoko.handover_exec import (
    BudgetApproval, HandoverError, HandoverPolicy, QuotaWindowState, SourceState,
    StageRecord, SubtaskRecord, TargetCandidate, execute_handover, receipt_digest,
)

PY = sys.executable
SHA_A = "a" * 64
SHA_B = "b" * 64
FAKE_KEY = "sk-" + "A1b2C3d4E5f6G7h8I9j0K1l2M3n4"


class NoNetwork(unittest.TestCase):
    def setUp(self):
        def blocked(*args, **kwargs):
            raise AssertionError("network access attempted")
        for target in ("socket.socket.connect", "socket.create_connection", "socket.getaddrinfo"):
            patcher = patch(target, blocked)
            patcher.start()
            self.addCleanup(patcher.stop)
        self.assertTrue(hasattr(socket, "socket"))


def good_target(**overrides) -> TargetCandidate:
    values = dict(
        provider="beta", account_scope="acct-b", availability="available", billing_mode="subscription",
        windows=(QuotaWindowState("5h", 80.0), QuotaWindowState("weekly", 60.0)),
        permissions=frozenset({"read", "write"}),
    )
    values.update(overrides)
    return TargetCandidate(**values)


SOURCE = SourceState("alpha", "acct-a", "exhausted")


def stages():
    return [
        StageRecord("plan", "completed", SHA_A, "planned"),
        StageRecord("build", "running", None, "half built", (
            SubtaskRecord("build-1", "completed", SHA_B, "module one"),
            SubtaskRecord("build-2", "running"),
        )),
        StageRecord("test", "pending"),
    ]


class HandoverExecutionTests(NoNetwork):
    def run_handover(self, targets=None, **kwargs):
        return execute_handover(
            source=kwargs.pop("source", SOURCE), targets=targets if targets is not None else [good_target()],
            stages=kwargs.pop("stages", stages()), checkpoint=kwargs.pop("checkpoint", {"step": 2}), **kwargs,
        )

    def test_successful_handover_preserves_completed_work_without_replay(self):
        receipt = self.run_handover(policy=HandoverPolicy(required_permissions=frozenset({"write"})))
        self.assertTrue(receipt.ok)
        self.assertEqual(receipt.to_provider, "beta")
        self.assertEqual([s["stage_id"] for s in receipt.completed_stages], ["plan"])
        self.assertEqual(receipt.completed_stages[0]["evidence_sha256"], SHA_A)
        self.assertEqual([s["stage_id"] for s in receipt.pending_stages], ["build", "test"])
        build = receipt.pending_stages[0]
        self.assertEqual(build["completed_subtask_ids"], ["build-1"])
        self.assertEqual(build["pending_subtask_ids"], ["build-2"])
        self.assertTrue(build["interrupted"])
        self.assertEqual(receipt.replay_stage_ids, ())
        self.assertFalse(receipt.paid_fallback_used)
        self.assertEqual(receipt.checkpoint, {"step": 2})

    def test_receipt_is_serializable_and_digest_is_stable(self):
        receipt = self.run_handover()
        data = json.loads(receipt.to_json())
        self.assertEqual(data["schema"], "oksoko.handover_receipt/1")
        self.assertEqual(data["digest"], receipt_digest(data))
        again = self.run_handover()
        self.assertEqual(receipt.digest, again.digest)
        self.assertEqual(receipt.snapshot_sha256, again.snapshot_sha256)
        changed = self.run_handover(checkpoint={"step": 3})
        self.assertNotEqual(receipt.digest, changed.digest)

    def test_inputs_are_not_mutated_and_mappings_are_accepted(self):
        raw = [{"id": "s1", "status": "completed", "evidence_sha256": SHA_A},
               {"id": "s2", "status": "pending", "subtasks": [{"id": "t1", "status": "pending"}]}]
        checkpoint = {"nested": {"k": [1, 2]}}
        before = json.dumps([raw, checkpoint], sort_keys=True)
        receipt = self.run_handover(stages=raw, checkpoint=checkpoint)
        self.assertTrue(receipt.ok)
        self.assertEqual(json.dumps([raw, checkpoint], sort_keys=True), before)
        receipt.checkpoint["nested"]["k"].append(3)
        self.assertEqual(checkpoint["nested"]["k"], [1, 2])

    def test_secrets_are_redacted_from_receipt(self):
        receipt = self.run_handover(
            checkpoint={"api_key": FAKE_KEY, "note": f"key {FAKE_KEY}"},
            stages=[StageRecord("s", "pending", summary=f"token {FAKE_KEY}")],
            reason=f"limit hit {FAKE_KEY}",
        )
        self.assertNotIn(FAKE_KEY, receipt.to_json())

    def test_first_eligible_target_is_chosen_and_rejections_are_recorded(self):
        bad = good_target(provider="gamma", availability="exhausted")
        receipt = self.run_handover(targets=[bad, good_target()])
        self.assertEqual(receipt.to_provider, "beta")
        self.assertFalse(receipt.decisions[0].eligible)
        self.assertIn("target_unavailable:exhausted", receipt.decisions[0].reasons)

    def test_limiting_quota_window_and_reserve_refuse(self):
        limiting = good_target(windows=(QuotaWindowState("5h", 80.0), QuotaWindowState("weekly", 12.0)))
        receipt = self.run_handover(targets=[limiting])  # 12 <= 10 threshold + 5 reserve
        self.assertEqual(receipt.status, "refused")
        self.assertIn("quota_window_limiting:weekly", receipt.decisions[0].reasons)
        relaxed = HandoverPolicy(min_remaining_pct=5.0, reserve_pct=0.0)
        self.assertTrue(self.run_handover(targets=[limiting], policy=relaxed).ok)

    def test_unknown_quota_fails_closed(self):
        for windows in ((), (QuotaWindowState("5h", None),), (QuotaWindowState("5h", float("nan")),)):
            receipt = self.run_handover(targets=[good_target(windows=windows)])
            self.assertEqual(receipt.status, "refused", windows)
            self.assertIsNone(receipt.to_provider)

    def test_unavailable_unknown_and_auth_required_targets_refuse(self):
        for availability in ("unknown", "auth_required", "offline", "exhausted"):
            receipt = self.run_handover(targets=[good_target(availability=availability)])
            self.assertEqual(receipt.status, "refused", availability)

    def test_shared_pool_with_exhausted_source_refuses(self):
        receipt = self.run_handover(targets=[good_target(account_scope="acct-a")])
        self.assertIn("shares_quota_pool_with_source", receipt.decisions[0].reasons)
        self.assertEqual(receipt.status, "refused")

    def test_unknown_account_scope_and_same_provider_refuse(self):
        self.assertEqual(self.run_handover(targets=[good_target(account_scope=None)]).status, "refused")
        self.assertEqual(self.run_handover(targets=[good_target(provider="alpha")]).status, "refused")

    def test_missing_permissions_refuse(self):
        policy = HandoverPolicy(required_permissions=frozenset({"write", "network"}))
        receipt = self.run_handover(policy=policy)
        self.assertEqual(receipt.status, "refused")
        self.assertIn("missing_permissions:network", receipt.decisions[0].reasons)

    def test_paid_fallback_never_without_explicit_budget(self):
        paid = good_target(billing_mode="paid_api", estimated_cost_usd=1.0)
        self.assertEqual(self.run_handover(targets=[paid]).status, "refused")
        for approval in (BudgetApproval("owner", 0.0), BudgetApproval("", 5.0), BudgetApproval("owner", 0.5)):
            receipt = self.run_handover(targets=[paid], policy=HandoverPolicy(paid_budget_approval=approval))
            self.assertEqual(receipt.status, "refused", approval)
        approved = HandoverPolicy(paid_budget_approval=BudgetApproval("owner", 2.0))
        receipt = self.run_handover(targets=[paid], policy=approved)
        self.assertTrue(receipt.ok)
        self.assertTrue(receipt.paid_fallback_used)

    def test_unknown_billing_fails_closed_and_free_tier_is_preferred_in_order(self):
        self.assertEqual(self.run_handover(targets=[good_target(billing_mode="unknown")]).status, "refused")
        self.assertEqual(self.run_handover(targets=[good_target(billing_mode="surprise")]).status, "refused")
        paid = good_target(provider="paid", billing_mode="paid_api", estimated_cost_usd=0.1)
        receipt = self.run_handover(
            targets=[good_target(provider="free", billing_mode="free"), paid],
            policy=HandoverPolicy(paid_budget_approval=BudgetApproval("owner", 5.0)),
        )
        self.assertEqual(receipt.to_provider, "free")
        self.assertFalse(receipt.paid_fallback_used)

    def test_completed_stage_without_evidence_is_refused_unless_policy_relaxes(self):
        raw = [StageRecord("s1", "completed"), StageRecord("s2", "pending")]
        receipt = self.run_handover(stages=raw)
        self.assertEqual(receipt.status, "refused")
        self.assertEqual(receipt.refusal_reasons[0], "snapshot_invalid")
        self.assertTrue(self.run_handover(stages=raw, policy=HandoverPolicy(require_stage_evidence=False)).ok)

    def test_completed_stage_with_open_subtask_is_refused(self):
        raw = [StageRecord("s1", "completed", SHA_A, subtasks=(SubtaskRecord("t", "pending"),))]
        self.assertEqual(self.run_handover(stages=raw).status, "refused")

    def test_nothing_to_hand_over_and_no_targets_refuse(self):
        done = [StageRecord("s1", "completed", SHA_A)]
        self.assertIn("nothing_to_hand_over", self.run_handover(stages=done).refusal_reasons)
        self.assertIn("no_targets_supplied", self.run_handover(targets=[]).refusal_reasons)

    def test_refused_receipt_still_preserves_snapshot(self):
        receipt = self.run_handover(targets=[good_target(availability="offline")])
        self.assertEqual(receipt.status, "refused")
        self.assertEqual([s["stage_id"] for s in receipt.completed_stages], ["plan"])
        self.assertEqual(receipt.replay_stage_ids, ())

    def test_malformed_input_raises(self):
        with self.assertRaises(HandoverError):
            self.run_handover(stages=[StageRecord("dup"), StageRecord("dup")])
        with self.assertRaises(HandoverError):
            self.run_handover(stages=[{"id": "x", "status": "bogus"}])
        with self.assertRaises(HandoverError):
            self.run_handover(stages="not-a-list")
        with self.assertRaises(HandoverError):
            self.run_handover(stages=[{"id": ""}])
        with self.assertRaises(HandoverError):
            self.run_handover(targets=["beta"])
        with self.assertRaises(HandoverError):
            self.run_handover(checkpoint=["not", "a", "mapping"])

    def test_commit_runs_only_on_admission_and_failure_fails_closed(self):
        calls = []
        self.run_handover(targets=[good_target(availability="offline")], commit=calls.append)
        self.assertEqual(calls, [])
        receipt = self.run_handover(commit=calls.append)
        self.assertEqual(len(calls), 1)
        self.assertIs(calls[0], receipt)

        def boom(_receipt):
            raise RuntimeError(f"disk full {FAKE_KEY}")
        failed = self.run_handover(commit=boom)
        self.assertEqual(failed.status, "refused")
        self.assertTrue(failed.refusal_reasons[0].startswith("commit_failed:"))
        self.assertNotIn(FAKE_KEY, failed.to_json())
        self.assertIsNone(failed.to_provider)


class AcceptanceTests(NoNetwork):
    def setUp(self):
        super().setUp()
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        (self.root / "sub").mkdir()

    def run_one(self, argv, **extra):
        spec = {"id": "c1", "argv": argv}
        spec.update(extra)
        return run_acceptance_criteria([spec], self.root)

    def test_passing_and_failing_criteria(self):
        report = run_acceptance_criteria([
            {"id": "ok", "argv": [PY, "-c", "print('hello')"], "stdout_contains": "hello"},
            {"id": "exit3", "argv": [PY, "-c", "raise SystemExit(3)"], "expect_exit": 3},
        ], self.root)
        self.assertTrue(report.passed)
        self.assertEqual([r.status for r in report.results], ["passed", "passed"])
        bad = self.run_one([PY, "-c", "raise SystemExit(1)"])
        self.assertFalse(bad.passed)
        self.assertEqual(bad.results[0].status, "failed")
        missing = self.run_one([PY, "-c", "print('x')"], stdout_contains="nope")
        self.assertEqual(missing.results[0].status, "failed")

    def test_dataclass_criteria_and_cwd(self):
        crit = AcceptanceCriterion("cwd", (PY, "-c", "import os;print(os.path.basename(os.getcwd()))"),
                                   cwd="sub", stdout_contains="sub")
        self.assertTrue(run_acceptance_criteria([crit], self.root).passed)

    def test_no_shell_is_ever_used(self):
        marker = self.root / "pwned"
        report = self.run_one([PY, "-c", "import sys;print(sys.argv[1])", f"x; touch {marker}"])
        self.assertTrue(report.passed)
        self.assertFalse(marker.exists())
        with patch("oksoko.acceptance.subprocess.Popen", side_effect=OSError("stop")) as popen:
            self.run_one([PY, "-c", "pass"])
        self.assertIs(popen.call_args.kwargs["shell"], False)

    def test_string_empty_and_malformed_commands_are_rejected_and_nothing_runs(self):
        marker = self.root / "ran"
        good = {"id": "good", "argv": [PY, "-c", f"open({str(marker)!r}, 'w').close()"]}
        cases = [
            "echo hi", [], [""], ["  "], [PY, 5], [PY, "a\x00b"], ["echo hi && rm -rf /"],
            ["ls;rm"], ["echo|cat"], ["$(whoami)"], ["`id`"], ["sh", "-c", "echo hi"],
            ["/bin/bash", "-c", "echo hi"], ["bash"], None,
        ]
        for argv in cases:
            report = run_acceptance_criteria([good, {"id": "bad", "argv": argv}], self.root)
            self.assertFalse(report.passed, argv)
            self.assertEqual([r.status for r in report.results], ["skipped", "rejected"], argv)
            self.assertFalse(marker.exists(), argv)

    def test_workspace_confinement(self):
        outside = tempfile.mkdtemp()
        self.addCleanup(os.rmdir, outside)
        for extra in ({"cwd": ".."}, {"cwd": outside}, {"cwd": "missing"}):
            report = self.run_one([PY, "-c", "pass"], **extra)
            self.assertEqual(report.results[0].status, "rejected", extra)
        link = self.root / "link"
        try:
            link.symlink_to(outside, target_is_directory=True)
        except OSError:
            self.skipTest("symlinks unavailable")
        self.assertEqual(self.run_one([PY, "-c", "pass"], cwd="link").results[0].status, "rejected")
        self.assertEqual(self.run_one(["../evil.sh"]).results[0].status, "rejected")
        self.assertEqual(self.run_one([PY, "../../etc/passwd"]).results[0].status, "rejected")
        self.assertEqual(self.run_one([PY, "/etc/passwd"]).results[0].status, "rejected")
        self.assertEqual(self.run_one([PY, "-c", "pass", "sub/../x.txt"]).results[0].status, "passed")

    def test_timeout_is_enforced_and_capped(self):
        started = __import__("time").monotonic()
        report = self.run_one([PY, "-c", "import time;time.sleep(30)"], timeout_s=0.5)
        self.assertLess(__import__("time").monotonic() - started, 10)
        self.assertEqual(report.results[0].status, "timeout")
        self.assertFalse(report.passed)
        capped = run_acceptance_criteria(
            [{"id": "c", "argv": [PY, "-c", "pass"], "timeout_s": 500}], self.root, max_timeout_s=60,
        )
        self.assertEqual(capped.results[0].status, "rejected")
        self.assertIn("cap", capped.results[0].detail)
        for bad in (0, -1, True, "5"):
            self.assertEqual(self.run_one([PY, "-c", "pass"], timeout_s=bad).results[0].status, "rejected", bad)

    def test_output_is_bounded_without_unbounded_memory(self):
        code = "import sys;sys.stdout.write('x'*1000000);sys.stderr.write('e'*500000)"
        report = run_acceptance_criteria(
            [{"id": "big", "argv": [PY, "-c", code]}], self.root, max_output_bytes=1024,
        )
        result = report.results[0]
        self.assertTrue(report.passed)
        self.assertLessEqual(len(result.stdout.encode()), 1024)
        self.assertLessEqual(len(result.stderr.encode()), 1024)
        self.assertTrue(result.stdout_truncated and result.stderr_truncated)

    def test_secrets_are_redacted_in_output_and_argv(self):
        code = f"print('key={FAKE_KEY}')"
        report = self.run_one([PY, "-c", code, f"--note={FAKE_KEY}"])
        blob = report.to_json()
        self.assertNotIn(FAKE_KEY, blob)
        self.assertTrue(report.passed)

    def test_environment_is_not_inherited(self):
        with patch.dict(os.environ, {"OKSOKO_TEST_SECRET_ENV": "leak-me"}):
            report = self.run_one([PY, "-c", "import os;print(os.environ.get('OKSOKO_TEST_SECRET_ENV','absent'))"],
                                  stdout_contains="absent")
        self.assertTrue(report.passed)

    def test_start_failure_is_an_error_not_a_crash(self):
        report = self.run_one(["definitely-not-a-real-binary-xyz"])
        self.assertEqual(report.results[0].status, "error")
        self.assertFalse(report.passed)

    def test_structural_errors_raise(self):
        for bad in ("echo", {"id": "x"}, None):
            with self.assertRaises(AcceptanceError):
                run_acceptance_criteria(bad, self.root)
        with self.assertRaises(AcceptanceError):
            run_acceptance_criteria([{"id": str(i), "argv": [PY, "-c", "pass"]} for i in range(5)], self.root, max_criteria=4)
        with self.assertRaises(AcceptanceError):
            run_acceptance_criteria([], self.root / "does-not-exist")
        with self.assertRaises(AcceptanceError):
            run_acceptance_criteria([], self.root, default_timeout_s=500, max_timeout_s=10)

    def test_empty_criteria_and_duplicate_ids_do_not_pass(self):
        self.assertFalse(run_acceptance_criteria([], self.root).passed)
        dup = [{"id": "d", "argv": [PY, "-c", "pass"]}, {"id": "d", "argv": [PY, "-c", "pass"]}]
        report = run_acceptance_criteria(dup, self.root)
        self.assertFalse(report.passed)
        self.assertEqual(report.results[1].status, "rejected")

    def test_digest_is_deterministic_binding_and_tamper_evident(self):
        spec = [{"id": "d", "argv": [PY, "-c", "print('same')"]}]
        first = run_acceptance_criteria(spec, self.root, bound_to=SHA_A)
        second = run_acceptance_criteria(spec, self.root, bound_to=SHA_A)
        self.assertEqual(first.digest(), second.digest())
        self.assertEqual(len(first.digest()), 64)
        self.assertNotEqual(first.digest(), run_acceptance_criteria(spec, self.root, bound_to=SHA_B).digest())
        self.assertNotEqual(first.digest(), run_acceptance_criteria(spec, self.root).digest())
        other = run_acceptance_criteria([{"id": "d", "argv": [PY, "-c", "print('diff')"]}], self.root, bound_to=SHA_A)
        self.assertNotEqual(first.digest(), other.digest())
        data = json.loads(first.to_json())
        self.assertEqual(data["digest"], first.digest())
        self.assertEqual(data["bound_to"], SHA_A)
        self.assertEqual(data["schema"], "oksoko.acceptance_report/1")
        self.assertNotIn(str(self.root), first.to_json().replace(self.root.name, ""))


if __name__ == "__main__":
    unittest.main()
