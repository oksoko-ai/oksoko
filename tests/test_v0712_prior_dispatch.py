"""Offline regressions for Round 2 retry against an inconsistent dispatch journal."""

import unittest
from copy import deepcopy
from unittest.mock import patch

from oksoko.adapters.fake import FakeScriptStep
from oksoko.core import QuotaAdmissionDenied
import test_v0712_packet_identity as identity


class PriorDispatchTests(unittest.TestCase):
    def setUp(self):
        self.fixture = identity.PacketIdentityTests()
        self.fixture.setUp()
        self.addCleanup(self.fixture.doCleanups)

    def interrupt(self, council, provider, sequence, *, completed=False):
        ids = []
        stage = council._stage
        delegate = self.fixture.engine.delegate_subtask

        def after_stage(summary, session, member, *args, **kwargs):
            result = stage(summary, session, member, *args, **kwargs)
            if (completed and summary["phase"] == "round_2" and member["provider"] == provider
                    and member["attempts"] == sequence):
                raise identity.Interrupted()
            return result

        def before_admission(*args, spec, **kwargs):
            adapter = getattr(self.fixture, provider)
            if (not completed and spec.provider == provider and identity._PART.search(spec.description)
                    and len(adapter.calls) == sequence):
                raise identity.Interrupted()
            return delegate(*args, spec=spec, **kwargs)

        with (patch.object(council, "_stage", side_effect=after_stage),
              patch.object(self.fixture.engine, "delegate_subtask", side_effect=before_admission),
              self.assertRaises(identity.Interrupted)):
            council.run("Review.", members=["alpha", "beta"], chair="alpha", rounds=2, on_start=ids.append)
        return council.read(ids[0])

    def reject(self, council, changed, error, **retry_options):
        council._save_summary(council.state / changed["id"], changed)
        with (patch.object(self.fixture.engine, "delegate_subtask") as delegate,
              self.assertRaisesRegex(ValueError, error)):
            council.retry(changed["id"], **retry_options)
        delegate.assert_not_called()
        persisted = council.read(changed["id"])
        for field in ("round_members", "round_reports", "quota_task_keys"):
            self.assertEqual(persisted[field], changed[field])

    def check_prior_key(self, council, saved, key, **retry_options):
        for corruption in ("missing", "duplicate", "replaced"):
            with self.subTest(corruption=corruption):
                changed = deepcopy(saved)
                keys = changed["quota_task_keys"]
                if corruption == "missing":
                    keys.remove(key)
                elif corruption == "duplicate":
                    keys.append(key)
                else:
                    keys[keys.index(key)] = "council:" + "0" * 64
                self.reject(council, changed, "quota journal", **retry_options)
        council._save_summary(council.state / saved["id"], saved)

    def test_active_v7_sequence_must_be_an_explicit_positive_integer(self):
        council = self.fixture.prepare(multipart=False)
        saved = self.interrupt(council, "beta", 1, completed=True)
        for sequence in (None, True, 1.0, 0, 2):
            with self.subTest(sequence=sequence):
                changed = deepcopy(saved)
                beta = changed["round_members"]["2"][1]
                part = beta["round_2_parts"][beta["active_round_2_part"]]
                if sequence is None:
                    part.pop("dispatch_sequence")
                else:
                    part["dispatch_sequence"] = sequence
                self.reject(council, changed, "Round 2 task identity", resume_chair=True)

        council._save_summary(council.state / saved["id"], saved)
        with patch.object(self.fixture.engine, "delegate_subtask") as delegate:
            completed = council.retry(saved["id"])
        delegate.assert_not_called()
        self.assertTrue(completed["round_2_complete"])

    def test_legacy_active_sequence_can_be_absent_when_the_key_still_matches(self):
        council = self.fixture.prepare(multipart=False)
        with patch("oksoko.council.SOURCE_EVALUATION_VERSION", 5):
            saved = self.interrupt(council, "beta", 1, completed=True)
        self.assertEqual(saved["round_2_transfer"]["version"], 5)
        beta = saved["round_members"]["2"][1]
        beta["round_2_parts"][beta["active_round_2_part"]].pop("dispatch_sequence")
        council._save_summary(council.state / saved["id"], saved)

        with patch.object(self.fixture.engine, "delegate_subtask") as delegate:
            completed = council.retry(saved["id"])
        delegate.assert_not_called()
        self.assertTrue(completed["round_2_complete"])

    def test_ordinary_retry_checks_earlier_packet_of_active_reviewer(self):
        council = self.fixture.prepare()
        saved = self.interrupt(council, "alpha", 2)
        alpha = saved["round_members"]["2"][0]
        first, second = alpha["round_2_parts"].values()
        self.assertEqual(second["dispatch"]["task_key"], alpha["task_key"])
        self.check_prior_key(council, saved, first["dispatch"]["task_key"])

        completed = council.retry(saved["id"])
        self.assertTrue(completed["round_2_complete"])
        self.assertEqual([len(adapter.calls) for adapter in (self.fixture.alpha, self.fixture.beta)], [3, 3])

    def test_ordinary_retry_checks_earlier_packet_of_separate_reviewer(self):
        council = self.fixture.prepare()
        saved = self.interrupt(council, "beta", 1)
        alpha = saved["round_members"]["2"][0]
        first, last = alpha["round_2_parts"].values()
        self.assertEqual(alpha["status"], "reported")
        self.assertNotEqual(first["dispatch"]["task_key"], last["dispatch"]["task_key"])
        self.check_prior_key(council, saved, first["dispatch"]["task_key"])

        self.assertTrue(council.retry(saved["id"])["round_2_complete"])

    def test_targeted_retry_checks_separate_reviewer_and_earlier_revision(self):
        council = self.fixture.prepare(beta_first="The initial evaluation was inconclusive.")
        saved = self.fixture.run_council(council)
        beta = saved["round_members"]["2"][1]
        part_id = next(iter(beta["round_2_parts"]))
        target = dict(retry_held="beta", retry_part=part_id)
        alpha_first = next(iter(saved["round_members"]["2"][0]["round_2_parts"].values()))
        self.check_prior_key(council, saved, alpha_first["dispatch"]["task_key"], **target)

        with patch.object(self.fixture.beta, "_dynamic_handler",
                          return_value=FakeScriptStep(stdout="The second evaluation was inconclusive.")):
            held = council.retry(saved["id"], **target)
        current = held["round_members"]["2"][1]["round_2_parts"][part_id]
        earlier, = current["previous_revisions"]
        self.check_prior_key(council, held, earlier["dispatch"]["task_key"], **target)

        retried = council.retry(saved["id"], **target)
        part = retried["round_members"]["2"][1]["round_2_parts"][part_id]
        self.assertEqual(part["evaluation"], "evaluated")
        self.assertEqual(len(part["previous_revisions"]), 2)

    def test_honest_quota_denial_retains_a_dispatch_without_a_managed_task(self):
        council = self.fixture.prepare()
        delegate = self.fixture.engine.delegate_subtask

        def deny(*args, spec, **kwargs):
            if spec.provider == "alpha" and identity._PART.search(spec.description) and len(self.fixture.alpha.calls) == 2:
                raise QuotaAdmissionDenied("Fixture denied before admission.")
            return delegate(*args, spec=spec, **kwargs)

        with patch.object(self.fixture.engine, "delegate_subtask", side_effect=deny):
            saved = self.fixture.run_council(council)
        first, denied = saved["round_members"]["2"][0]["round_2_parts"].values()
        self.assertEqual(first["evaluation"], "evaluated")
        self.assertEqual(denied["delivery"], "pending")
        self.assertIsNone(denied["task_id"])
        self.assertIn(denied["dispatch"]["task_key"], saved["quota_task_keys"])
        with patch.object(self.fixture.engine, "delegate_subtask", wraps=delegate) as retry:
            completed = council.retry(saved["id"])
        retry.assert_called_once()
        self.assertTrue(completed["round_2_complete"])
