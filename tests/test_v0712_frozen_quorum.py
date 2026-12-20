"""Offline regressions for frozen council participation and reviewer identity."""

import json
import re
from copy import deepcopy
from dataclasses import replace
from unittest.mock import patch

from oksoko.adapters.fake import FakeScriptStep
from oksoko.council import Council, council_outcome
from oksoko.models import PermissionScope
from test_v068_council_command import CouncilCommandCase
from test_v071_council_round2 import _PART, answer, evaluation_for_prompt


class Interrupted(Exception):
    pass


class FrozenQuorumTests(CouncilCommandCase):
    def prepare(self, *, rounds=1, fail_gamma=False):
        council = Council(self.engine, self.repo)
        ids = []

        def handler(name, request, count):
            if _PART.search(request.prompt):
                return FakeScriptStep(stdout=answer(evaluation_for_prompt(request.prompt)))
            if "Synthesize the indexed" in request.prompt:
                ids = dict.fromkeys(re.findall(r"(?:r[12]-\d+|alpha|beta|gamma):(?:F-01|SEG-1)", request.prompt))
                return FakeScriptStep(stdout="\n".join(
                    json.dumps({"id": key, "disposition": "accepted"}) for key in ids
                ))
            if fail_gamma and name == "gamma" and count == 1:
                return FakeScriptStep(stdout="")
            return FakeScriptStep(stdout=f"F-01 | solution.txt | low | Finding from {name} | Evidence from {name}")

        for adapter in (self.alpha, self.beta, self.gamma):
            def respond(request, count, name=adapter.name):
                return handler(name, request, count)

            self.enterContext(patch.object(adapter, "_dynamic_handler", respond))

        stage = council._stage
        review = council._review_round_two_member

        def before_chair(summary, *args, **kwargs):
            if summary["phase"] == "synthesis":
                raise Interrupted()
            return stage(summary, *args, **kwargs)

        def before_beta(directory, summary, session, member, *args, **kwargs):
            if fail_gamma and member["provider"] == "beta":
                raise Interrupted()
            return review(directory, summary, session, member, *args, **kwargs)

        names = ["alpha", "beta", "gamma"] if fail_gamma else ["alpha", "beta"]
        with (patch.object(council, "_stage", side_effect=before_chair),
              patch.object(council, "_review_round_two_member", side_effect=before_beta),
              self.assertRaises(Interrupted)):
            council.run("Review the fixture.", members=names, chair="alpha", rounds=rounds, on_start=ids.append)
        return council, council.read(ids[0])

    def test_late_report_cannot_complete_a_frozen_two_round_council(self):
        council, initial = self.prepare(rounds=2, fail_gamma=True)
        self.assertEqual(initial["round_1_snapshot"], ["r1-1", "r1-2"])
        self.assertEqual([entry["provider"] for entry in initial["round_reports"]["2"]], ["alpha"])
        before = tuple(len(adapter.calls) for adapter in (self.alpha, self.beta, self.gamma))

        retried = council.retry(initial["id"])
        self.assertEqual(tuple(len(adapter.calls) for adapter in (self.alpha, self.beta, self.gamma)),
                         (before[0], before[1] + 1, before[2] + 1))
        for key in ("round_1_snapshot", "frozen_binding", "round_2_transfer"):
            self.assertEqual(retried[key], initial[key])
        self.assertEqual(retried["round_reports"]["1"][:2], initial["round_reports"]["1"])
        self.assertEqual(retried["round_reports"]["2"][:1], initial["round_reports"]["2"])
        self.assertEqual(retried["round_reports"]["1"][-1]["report_id"], "r1-3")
        self.assertTrue(all(member["evaluated_reports"] == initial["round_1_snapshot"]
                            for member in retried["round_members"]["2"]))
        self.assertFalse(retried["round_2_complete"])
        self.assertEqual(retried["retry_status"], "partial")

        with patch.object(self.engine, "delegate_subtask", wraps=self.engine.delegate_subtask) as delegate:
            held = council.retry(initial["id"], resume_chair=True)
        delegate.assert_not_called()
        self.assertEqual(held["chair_continuation"], "member_evidence_incomplete")
        outcome = council_outcome(council.read(initial["id"]))
        self.assertEqual(outcome["rounds"], {"1": {"requested": 3, "reported": 3},
                                             "2": {"requested": 2, "reported": 2}})
        self.assertFalse(outcome["participation_complete"])
        self.assertFalse(outcome["complete"])

    def test_chair_resume_requires_distinct_bound_reviewer_tasks(self):
        council, initial = self.prepare()
        directory = council.state / initial["id"]
        alpha, beta = initial["round_members"]["1"]
        for corruption in ("duplicate", "swapped", "write_scope"):
            with self.subTest(corruption=corruption):
                changed = deepcopy(initial)
                members = changed["round_members"]["1"]
                reports = changed["round_reports"]["1"]
                if corruption == "duplicate":
                    members[1]["task_id"] = reports[1]["task_id"] = alpha["task_id"]
                elif corruption == "swapped":
                    for member, report, other in zip(members, reports, (beta, alpha)):
                        member["task_id"] = report["task_id"] = other["task_id"]
                        member["task_key"] = other["task_key"]
                council._save_summary(directory, changed)
                find_task = self.engine.store.find_task_by_idempotency_key

                def task_with_scope(project_id, key):
                    task = find_task(project_id, key)
                    if corruption == "write_scope" and key == beta["task_key"]:
                        return replace(task, permission_scope=PermissionScope.WORKSPACE_WRITE)
                    return task

                with (patch.object(self.engine.store, "find_task_by_idempotency_key", side_effect=task_with_scope),
                      patch.object(self.engine, "delegate_subtask", wraps=self.engine.delegate_subtask) as delegate):
                    held = council.retry(initial["id"], resume_chair=True)
                delegate.assert_not_called()
                self.assertEqual(held["chair_continuation"], "member_evidence_incomplete")
                self.assertFalse(council_outcome(held)["complete"])

        council._save_summary(directory, initial)
        resumed = council.retry(initial["id"], resume_chair=True)
        self.assertTrue(council_outcome(resumed)["complete"], resumed.get("chair_continuation"))

    def test_two_round_chair_resume_counts_verified_packet_tasks(self):
        council, initial = self.prepare(rounds=2)
        self.assertTrue(initial["round_2_complete"])
        directory = council.state / initial["id"]
        changed = deepcopy(initial)
        alpha, beta = changed["round_members"]["2"]
        part_id = changed["round_2_transfer"]["parts"][-1]["id"]
        beta["round_2_parts"][part_id] = deepcopy(alpha["round_2_parts"][part_id])
        changed["round_reports"]["2"][1]["task_id"] = changed["round_reports"]["2"][0]["task_id"]
        council._save_summary(directory, changed)
        with patch.object(self.engine, "delegate_subtask", wraps=self.engine.delegate_subtask) as delegate:
            held = council.retry(initial["id"], resume_chair=True)
        delegate.assert_not_called()
        self.assertEqual(held["chair_continuation"], "member_evidence_incomplete")

        council._save_summary(directory, initial)
        resumed = council.retry(initial["id"], resume_chair=True)
        self.assertTrue(council_outcome(resumed)["complete"], resumed.get("chair_continuation"))

    def test_recover_running_review_rejects_another_members_key(self):
        council, initial = self.prepare()
        alpha, beta = initial["round_members"]["1"]
        beta.update(status="running", task_key=alpha["task_key"],
                    pending_report_sha256=initial["round_reports"]["1"][0]["sha256"])
        initial["round_reports"]["1"].pop()
        council._save_summary(council.state / initial["id"], initial)

        with (patch.object(self.engine, "delegate_subtask", wraps=self.engine.delegate_subtask) as delegate,
              self.assertRaisesRegex(ValueError, "saved review task has changed")):
            council.retry(initial["id"], resume_chair=True)
        delegate.assert_not_called()
        self.assertEqual(len(council.read(initial["id"])["round_reports"]["1"]), 1)
