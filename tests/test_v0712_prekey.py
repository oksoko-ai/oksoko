"""Regressions for interruption before a Round 2 dispatch is saved."""

import unittest
from copy import deepcopy
from unittest.mock import patch

import test_v0712_packet_identity as identity


class PrekeyTests(unittest.TestCase):
    def setUp(self):
        self.fixture = identity.PacketIdentityTests()
        self.fixture.setUp()
        self.addCleanup(self.fixture.doCleanups)

    def interrupt_first_packet(self, council):
        ids = []
        stage = council._stage

        def interrupt(summary, *args, **kwargs):
            if summary["phase"] == "round_2":
                raise KeyboardInterrupt
            return stage(summary, *args, **kwargs)

        with patch.object(council, "_stage", side_effect=interrupt), self.assertRaises(KeyboardInterrupt):
            council.run("Review.", members=["alpha", "beta"], chair="alpha", rounds=2, on_start=ids.append)
        return council.read(ids[0])

    def test_retry_resumes_first_packet_without_repeating_round_one(self):
        council = self.fixture.prepare(multipart=False)
        saved = self.interrupt_first_packet(council)
        alpha = saved["round_members"]["2"][0]
        self.assertNotIn("active_round_2_part", alpha)
        self.assertEqual(len(saved["quota_task_keys"]), 2)

        completed = council.retry(saved["id"])

        self.assertEqual(len(completed["round_reports"]["2"]), 2)
        self.assertEqual(len(self.fixture.alpha.calls) + len(self.fixture.beta.calls), 4)
        for field in ("round_1_snapshot", "frozen_binding", "round_2_transfer"):
            self.assertEqual(completed[field], saved[field])
        self.assertEqual(completed["round_reports"]["1"], saved["round_reports"]["1"])

    def test_retry_rejects_legacy_active_packet_without_dispatch_identity(self):
        council = self.fixture.prepare(multipart=False)
        saved = self.interrupt_first_packet(council)
        alpha = saved["round_members"]["2"][0]
        alpha["active_round_2_part"] = next(iter(alpha["round_2_parts"]))
        council._save_summary(council.state / saved["id"], saved)

        with (patch.object(self.fixture.engine, "delegate_subtask") as delegate,
              self.assertRaisesRegex(ValueError, "no verifiable dispatch identity")):
            council.retry(saved["id"])
        delegate.assert_not_called()

    def test_retry_preserves_prior_packet_when_later_dispatch_save_is_interrupted(self):
        council = self.fixture.prepare()
        ids = []
        save = council._save_summary
        interrupted = False

        def interrupt(directory, summary):
            nonlocal interrupted
            if summary["phase"] == "round_2" and not interrupted:
                alpha = summary["round_members"]["2"][0]
                if alpha.get("active_round_2_part") and alpha.get("attempts") == 2:
                    interrupted = True
                    raise KeyboardInterrupt
            save(directory, summary)

        with patch.object(council, "_save_summary", side_effect=interrupt), self.assertRaises(KeyboardInterrupt):
            council.run("Review.", members=["alpha", "beta"], chair="alpha", rounds=2, on_start=ids.append)
        saved = council.read(ids[0])
        alpha = saved["round_members"]["2"][0]
        first, second = alpha["round_2_parts"].values()
        self.assertEqual(alpha["attempts"], 1)
        self.assertEqual(alpha["task_id"], first["task_id"])
        self.assertEqual(second, {"delivery": "pending", "evaluation": "pending"})
        self.assertEqual(len(saved["quota_task_keys"]), 3)

        completed = council.retry(saved["id"])

        self.assertTrue(completed["round_2_complete"])
        self.assertEqual(list(completed["round_members"]["2"][0]["round_2_parts"].values())[0], first)
        self.assertEqual([len(adapter.calls) for adapter in (self.fixture.alpha, self.fixture.beta)], [3, 3])

    def test_interrupted_held_retry_preserves_receipt_and_requires_renewed_selection(self):
        council = self.fixture.prepare(beta_first="The first evaluation was inconclusive.")
        saved = self.fixture.run_council(council)
        with patch.object(council, "_stage", side_effect=KeyboardInterrupt):
            cancelled = council.retry(saved["id"], retry_held="beta")
        self.assertEqual(cancelled["retry_status"], "cancelled")
        self.assertEqual(cancelled["round_members"]["2"][1], saved["round_members"]["2"][1])
        self.assertEqual(cancelled["quota_task_keys"], saved["quota_task_keys"])
        with patch.object(self.fixture.engine, "delegate_subtask") as delegate:
            council.retry(saved["id"])
        delegate.assert_not_called()
        self.assertTrue(council.retry(saved["id"], retry_held="beta")["round_2_complete"])

    def test_retry_rejects_missing_dispatch_journal_entry(self):
        council = self.fixture.prepare(multipart=False)
        ids = []
        delegate = self.fixture.engine.delegate_subtask

        def interrupt(*args, spec, **kwargs):
            if identity._PART.search(spec.description):
                raise KeyboardInterrupt
            return delegate(*args, spec=spec, **kwargs)

        with (patch.object(self.fixture.engine, "delegate_subtask", side_effect=interrupt),
              self.assertRaises(KeyboardInterrupt)):
            council.run("Review.", members=["alpha", "beta"], chair="alpha", rounds=2, on_start=ids.append)
        saved = council.read(ids[0])
        changed = deepcopy(saved)
        changed["quota_task_keys"].pop()
        directory = council.state / saved["id"]
        council._save_summary(directory, changed)
        with (patch.object(self.fixture.engine, "delegate_subtask") as call,
              self.assertRaisesRegex(ValueError, "quota journal")):
            council.retry(saved["id"])
        call.assert_not_called()

        council._save_summary(directory, saved)
        self.assertTrue(council.retry(saved["id"])["round_2_complete"])
