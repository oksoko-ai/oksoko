"""Offline regressions for council packet identity and persisted recovery holds."""

import json
import re
from copy import deepcopy
from dataclasses import replace
from unittest.mock import patch

from oksoko.adapters.fake import FakeScriptStep
from oksoko.council import Council, council_outcome
from oksoko.models import PermissionScope
from oksoko.panel_council_routes import council_view
from test_v068_council_command import CouncilCommandCase
from test_v071_council_round2 import _PART, answer, evaluation_for_prompt


class Interrupted(Exception):
    pass


class PacketIdentityTests(CouncilCommandCase):
    def prepare(self, *, multipart=True, beta_first=None):
        self.enterContext(patch("oksoko.council._ROUND_CONTEXT_BYTES", 3800 if multipart else 65536))
        council = Council(self.engine, self.repo)
        for adapter in (self.alpha, self.beta):
            def reply(request, count, name=adapter.name):
                if _PART.search(request.prompt):
                    if name == "beta" and count == 2 and beta_first is not None:
                        return FakeScriptStep(stdout=beta_first)
                    return FakeScriptStep(stdout=answer(evaluation_for_prompt(request.prompt)))
                if "Synthesize the indexed" in request.prompt:
                    ids = dict.fromkeys(re.findall(r"r[12]-\d+:(?:F-01|SEG-1)", request.prompt))
                    return FakeScriptStep(stdout="\n".join(
                        json.dumps({"id": ref, "disposition": "accepted"}) for ref in ids
                    ))
                finding = f"F-01 | solution.txt | low | Finding from {name} | Evidence from {name}"
                body = finding + "\n" + name[0] * 1000 if multipart else finding
                return FakeScriptStep(stdout=body)

            self.enterContext(patch.object(adapter, "_dynamic_handler", reply))
        return council

    def run_council(self, council, *, before_chair=False):
        ids = []
        stage = council._stage

        def interrupt(summary, *args, **kwargs):
            if summary["phase"] == "synthesis":
                raise Interrupted()
            return stage(summary, *args, **kwargs)

        args = dict(members=["alpha", "beta"], chair="alpha", rounds=2, on_start=ids.append)
        if before_chair:
            with patch.object(council, "_stage", side_effect=interrupt), self.assertRaises(Interrupted):
                council.run("Review the fixture.", **args)
        else:
            council.run("Review the fixture.", **args)
        return council.read(ids[0])

    @staticmethod
    def beta_parts(run):
        beta = run["round_members"]["2"][1]
        return list(beta["round_2_parts"].values())

    def test_chair_requires_first_packet_task_and_attempt(self):
        council = self.prepare()
        run = self.run_council(council, before_chair=True)
        first, last = self.beta_parts(run)
        self.assertNotEqual(first["task_id"], last["task_id"])
        find = self.engine.store.find_task_by_idempotency_key
        key = first["dispatch"]["task_key"]

        for corruption in ("missing", "scope", "project", "attempt"):
            with self.subTest(corruption=corruption):
                def find_task(project_id, task_key):
                    task = find(project_id, task_key)
                    if task_key != key:
                        return task
                    if corruption == "missing":
                        return None
                    if corruption == "scope":
                        return replace(task, permission_scope=PermissionScope.WORKSPACE_WRITE)
                    if corruption == "project":
                        return replace(task, project_id="another-project")
                    return task

                initial = deepcopy(run)
                if corruption == "attempt":
                    self.beta_parts(initial)[0]["attempt_id"] = last["attempt_id"]
                council._save_summary(council.state / run["id"], initial)
                with (patch.object(self.engine.store, "find_task_by_idempotency_key", side_effect=find_task),
                      patch.object(self.engine, "delegate_subtask", wraps=self.engine.delegate_subtask) as delegate):
                    held = council.retry(run["id"], resume_chair=True)
                delegate.assert_not_called()
                self.assertEqual(held["chair_continuation"], "member_evidence_incomplete")

        council._save_summary(council.state / run["id"], run)
        completed = council.retry(run["id"], resume_chair=True)
        self.assertTrue(council_outcome(completed)["complete"], completed.get("chair_continuation"))

    def test_corrupt_earlier_packet_does_not_supply_retry_quorum(self):
        council = self.prepare()
        initial = self.run_council(council, before_chair=True)
        alpha = initial["round_members"]["2"][0]
        alpha["status"] = "planned"
        alpha["round_2_parts"] = dict.fromkeys(alpha["round_2_parts"],
                                               {"delivery": "pending", "evaluation": "pending"})
        initial["round_reports"]["2"].pop(0)
        self.beta_parts(initial)[0]["response_sha256"] = "0" * 64
        council._save_summary(council.state / initial["id"], initial)

        with patch.object(self.engine, "delegate_subtask", wraps=self.engine.delegate_subtask) as delegate:
            held = council.retry(initial["id"])
        delegate.assert_not_called()
        self.assertEqual(held["stop_code"], "quorum")
        self.assertEqual(held["retry_status"], "partial")

    def test_chair_requires_earlier_revision_after_successful_member_retry(self):
        council = self.prepare(beta_first="The first evaluation was inconclusive.")
        run = self.run_council(council)
        retried = council.retry(run["id"], retry_held="beta")
        self.assertTrue(retried["round_2_complete"])
        first, _ = self.beta_parts(retried)
        previous, = first["previous_revisions"]
        key = previous["dispatch"]["task_key"]
        find = self.engine.store.find_task_by_idempotency_key

        with (patch.object(self.engine.store, "find_task_by_idempotency_key",
                           side_effect=lambda project_id, task_key:
                           None if task_key == key else find(project_id, task_key)),
              patch.object(self.engine, "delegate_subtask", wraps=self.engine.delegate_subtask) as delegate):
            held = council.retry(run["id"], resume_chair=True)
        delegate.assert_not_called()
        self.assertEqual(held["chair_continuation"], "member_evidence_incomplete")

        completed = council.retry(run["id"], resume_chair=True)
        self.assertTrue(council_outcome(completed)["complete"], completed.get("chair_continuation"))

    def test_recovery_hold_invalidates_completed_cli_and_panel_outcome(self):
        council = self.prepare()
        run = self.run_council(council)
        self.assertTrue(council_outcome(run)["complete"])
        first, _ = self.beta_parts(run)
        key = first["dispatch"]["task_key"]
        find = self.engine.store.find_task_by_idempotency_key

        with patch.object(self.engine.store, "find_task_by_idempotency_key",
                          side_effect=lambda project_id, task_key:
                          None if task_key == key else find(project_id, task_key)):
            held = council.retry(run["id"], resume_chair=True)
        self.assertEqual(held["chair_continuation"], "member_evidence_incomplete")
        self.assertFalse(council_outcome(held)["complete"])
        self.assert_held_on_read(council, run)

        changed = deepcopy(run)
        changed["chair"] = "beta"
        council._save_summary(council.state / run["id"], changed)
        held = council.retry(run["id"], resume_chair=True)
        self.assertEqual(held["chair_continuation"], "receipt_unverified")
        self.assert_held_on_read(council, run)

    def assert_held_on_read(self, council, initial):
        council_id = initial["id"]
        reopened = self.council("status", council_id, "--strict", expected=3)
        self.assertFalse(reopened["outcome"]["complete"])
        self.assertFalse(council_view(council.read(council_id))["complete"])
        for field in ("finding_tracking", "finding_decision_history", "synthesis_calls"):
            self.assertEqual(reopened[field], initial[field])

    def test_interrupted_empty_replacement_recovers_only_its_own_task(self):
        council = self.prepare(multipart=False, beta_first="")
        run = self.run_council(council)
        old, = self.beta_parts(run)
        self.assertTrue(old["retry_empty"])
        stage = council._stage
        replacement_ids = []

        def interrupt(summary, session, member, *args, **kwargs):
            result = stage(summary, session, member, *args, **kwargs)
            if summary["phase"] == "round_2" and member["provider"] == "beta":
                replacement_ids.append(result["task_id"])
                raise Interrupted()
            return result

        with patch.object(council, "_stage", side_effect=interrupt), self.assertRaises(Interrupted):
            council.retry(run["id"])
        interrupted = council.read(run["id"])
        current, = self.beta_parts(interrupted)
        self.assertIsNone(current.get("task_id"))
        replacement, = replacement_ids
        self.assertNotEqual(replacement, old["task_id"])

        changed = deepcopy(interrupted)
        self.beta_parts(changed)[0]["task_id"] = old["task_id"]
        directory = council.state / run["id"]
        council._save_summary(directory, changed)
        with self.assertRaisesRegex(ValueError, "saved Round 2 task has changed"):
            council.retry(run["id"])

        council._save_summary(directory, interrupted)
        with patch.object(self.engine, "delegate_subtask", wraps=self.engine.delegate_subtask) as delegate:
            recovered = council.retry(run["id"])
        delegate.assert_not_called()
        self.assertEqual(self.beta_parts(recovered)[0]["task_id"], replacement)
        self.assertTrue(recovered["round_2_complete"])
        completed = council.retry(run["id"], resume_chair=True)
        self.assertTrue(council_outcome(completed)["complete"], completed.get("chair_continuation"))
