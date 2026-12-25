"""In-memory regressions for review dispatch admission and recovery."""

import json
import unittest
from contextlib import nullcontext
from copy import deepcopy
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from oksoko.council import Council, _digest, _ROUND_CONTEXT_BYTES
from oksoko.models import TaskStatus


class LegacyAdmissionTests(unittest.TestCase):
    def setUp(self):
        self.council = council = Council.__new__(Council)
        self.engine = council.engine = Mock()
        council.root = Path("/project")
        council.state = Path("/state")
        council.project = SimpleNamespace(project_id="project")
        council.lang = "en"
        council.directory_identity = None
        self.engine.store.find_task_by_idempotency_key.return_value = None
        self.engine.store.list_attempts.return_value = []
        self.engine.delegate_subtask.side_effect = self.finish_task
        self.files = {}
        self.enterContext(patch("oksoko.council._validate_private_directory"))
        self.enterContext(patch("oksoko.council._load", side_effect=self.load))
        self.enterContext(patch("oksoko.council._save", side_effect=self.save))
        self.enterContext(patch("oksoko.council.get_platform",
                                return_value=SimpleNamespace(directory_lock=lambda path: nullcontext())))
        self.enterContext(patch("oksoko.council.inspect_git",
                                return_value=SimpleNamespace(head_sha="base", is_dirty=False)))
        self.enterContext(patch.object(council, "_eligible", side_effect=lambda names, **kwargs: (names, {})))
        self.enterContext(patch.object(council, "_quorum", side_effect=lambda names: len(set(names)) >= 2))
        self.enterContext(patch.object(council, "_member", side_effect=lambda spec: self.member(spec.profile, 1, 1)))
        self.enterContext(patch.object(council, "_round_two_prompt_size", return_value=100))
        first = [self.member(name, 1, index) for index, name in enumerate(("alpha", "beta"), 1)]
        second = [self.member(name, 2, index) for index, name in enumerate(("alpha", "beta"), 1)]
        summary = self.summary = {
            "id": "a" * 32, "base_commit": "base", "brief": "Review.", "brief_sha256": _digest("Review."),
            "report_version": 1, "pinned_checkout": True, "rounds": 2, "timeout": None,
            "phase": "round_2", "status": "stopped", "explicit_members": True,
            "members": first, "round_members": {"1": first, "2": second}, "round_reports": {"1": [], "2": []},
            "round_1_snapshot": ["r1-1", "r1-2"], "round_2_transfer": {"version": 1},
            "roles": {"writer": None, "chair": None}, "skipped": [], "quota_task_keys": [], "reviewers": [],
        }
        self.directory = council.state / summary["id"]
        for index, member in enumerate(first, 1):
            text = f"Report {index}"
            filename = f"review-{index}.md"
            self.save(self.directory / filename, text)
            summary["round_reports"]["1"].append(dict(provider=member["provider"], report_id=member["report_id"],
                                                       file=filename, sha256=_digest(text)))
            self.dispatch(member, 1)
            member["status"] = "reported"
        summary["frozen_binding"] = council._frozen_binding(summary)
        sources, (self.packet,) = council._round_prompt(self.directory, summary, 2)
        summary["round_2_transfer"].update({
            "frozen_binding": summary["frozen_binding"], "budget_bytes": _ROUND_CONTEXT_BYTES,
            "mode": "single", "sources": sources,
            "parts": [dict(self.packet.index(), prompt_sha256=_digest(self.packet.prompt))],
        })
        for member in second:
            member["round_2_parts"] = {"all": {"delivery": "pending", "evaluation": "pending"}}

    @staticmethod
    def member(provider, round_no, index):
        return {
            "provider": provider, "round": round_no, "report_id": f"r{round_no}-{index}",
            "agent": provider, "effective_quota_pool": provider, "configured_model": None,
            "model": {"requested": None, "planned": None, "sent": None, "verified": "unknown"},
            "effort": {"requested": None, "planned": None, "sent": None, "verified": "unknown"},
            "status": "planned", "started": False, "accessible_reports": [],
        }

    def load(self, path):
        try:
            return self.files[path]
        except KeyError:
            raise FileNotFoundError(path) from None

    def save(self, path, text, **kwargs):
        self.files[path] = text

    def finish_task(self, *, spec, **kwargs):
        return {"status": TaskStatus.SUCCEEDED.value, "task_id": spec.idempotency_key, "output": "A review."}

    def dispatch(self, member, sequence):
        # v0.7.10 stored this ordered binding and omitted packet dispatch sequences.
        round_no = member["round"]
        phase, prompt = (
            ("review", self.council._round_prompt(None, self.summary, 1)) if round_no == 1
            else ("round_2", self.packet.prompt)
        )
        binding = [self.summary["id"], "base", self.summary["report_version"], phase, round_no,
                   member["provider"], None, None, sequence, _digest(prompt)]
        key = "council:" + _digest(json.dumps(binding))
        member.update(attempts=sequence, task_key=key)
        self.summary["quota_task_keys"].append(key)
        return key

    def retry(self, **kwargs):
        self.summary["review_binding"] = self.council._review_binding(self.summary)
        self.council._save_summary(self.directory, self.summary)
        return self.council.retry(self.summary["id"], **kwargs)

    def legacy_denial(self):
        alpha = self.summary["round_members"]["2"][0]
        key = self.dispatch(alpha, 1)
        alpha.update(status="skipped", code="quota_wait", task_id=None)
        part = alpha["round_2_parts"]["all"]
        part.update(task_id=None, prompt_bytes=100)
        self.summary["skipped"].append({
            "phase": "round_2", "round": 2, "provider": "alpha", "task_id": None, "code": "quota_wait",
            "agent": "alpha", "effective_quota_pool": "alpha",
        })
        return alpha, part, key

    def test_ordinary_retry_admits_a_legacy_taskless_quota_denial(self):
        _, _, key = self.legacy_denial()
        completed = self.retry()
        self.assertTrue(completed["round_2_complete"])
        self.assertEqual(completed["quota_task_keys"].count(key), 1)
        self.assertEqual(completed["round_members"]["2"][0]["attempts"], 2)

    def test_targeted_retry_accepts_another_reviewers_legacy_quota_denial(self):
        _, _, key = self.legacy_denial()
        beta = self.summary["round_members"]["2"][1]
        old_key = self.dispatch(beta, 1)
        response = "The evaluation was incomplete."
        beta["round_2_parts"]["all"].update(delivery="delivered", evaluation="missing",
                                             task_id="old-task", response_sha256=_digest(response))
        beta.update(status="held", code="round_2_evaluation_missing", task_id="old-task")
        self.save(self.council._round_two_response_path(self.directory, beta, self.packet), response)
        self.engine.store.get_task.return_value = SimpleNamespace(idempotency_key=old_key)
        # A legacy targeted retry writes a new receipt instead of replacing the old response file.
        result = self.retry(retry_held="beta", retry_part="all")
        self.assertEqual(result["round_members"]["2"][1]["status"], "reported")
        self.assertIn(key, result["quota_task_keys"])
        self.assertEqual([call.kwargs["spec"].provider for call in self.engine.delegate_subtask.call_args_list], ["beta"])

    def test_unverified_legacy_denial_stops_before_admission(self):
        self.legacy_denial()
        original = deepcopy(self.summary)
        for damage in ("skip", "key", "sequence", "duplicate", "task", "managed_task", "response", "hold"):
            with self.subTest(damage=damage):
                self.summary = deepcopy(original)
                alpha = self.summary["round_members"]["2"][0]
                part = alpha["round_2_parts"]["all"]
                key = alpha["task_key"]
                self.engine.store.find_task_by_idempotency_key.return_value = None
                if damage == "skip":
                    self.summary["skipped"].clear()
                elif damage == "key":
                    self.summary["quota_task_keys"].remove(key)
                    alpha["task_key"] = "council:" + "f" * 64
                    self.summary["quota_task_keys"].append(alpha["task_key"])
                elif damage == "sequence":
                    self.dispatch(alpha, 2)
                    alpha["task_key"] = key
                elif damage == "duplicate":
                    self.summary["quota_task_keys"].append(key)
                elif damage == "task":
                    alpha["task_id"] = "contradictory-task"
                elif damage == "managed_task":
                    self.engine.store.find_task_by_idempotency_key.return_value = SimpleNamespace(task_id="found")
                elif damage == "response":
                    part["response_sha256"] = _digest("contradictory response")
                else:
                    alpha.update(status="held", code="round_2_evaluation_missing")
                with self.assertRaisesRegex(ValueError, "quota journal"):
                    self.retry()
                self.engine.delegate_subtask.assert_not_called()

    def prepare_round_one_retry(self):
        gamma = self.member("gamma", 1, 3)
        self.summary["members"].append(gamma)
        self.dispatch(gamma, 1)
        gamma.update(status="failed", code="timeout", task_id="earlier-gamma-task", started=True)
        gamma["model"]["sent"] = "earlier-model"
        gamma["effort"]["verified"] = "earlier-effort"
        self.enterContext(patch.object(self.council, "_reported_reviewers", return_value=["alpha", "beta"]))
        return gamma

    def test_round_one_retry_rolls_back_only_the_unsaved_dispatch(self):
        previous = deepcopy(self.prepare_round_one_retry())
        keys = self.summary["quota_task_keys"][:]
        binding = self.council._stage_task_binding
        save = self.council._save_summary

        def before_append(summary, member, *args):
            if member["provider"] == "gamma" and member["status"] == "running":
                raise KeyboardInterrupt
            return binding(summary, member, *args)

        def after_append(directory, summary):
            gamma = summary["round_members"]["1"][2]
            if gamma["status"] == "running" and summary["phase"] == "review":
                raise KeyboardInterrupt
            save(directory, summary)

        for target, method, interrupt in (
            (self.council, "_stage_task_binding", before_append),
            (self.council, "_save_summary", after_append),
        ):
            with self.subTest(method=method), patch.object(target, method, side_effect=interrupt):
                cancelled = self.retry()
                self.assertEqual(cancelled["retry_status"], "cancelled")
                self.assertEqual(cancelled["round_members"]["1"][2], previous)
                self.assertEqual(cancelled["quota_task_keys"], keys)
                self.engine.delegate_subtask.assert_not_called()

        retried = self.council.retry(self.summary["id"])
        self.assertEqual(retried["round_members"]["1"][2]["attempts"], 2)
        self.assertEqual(retried["round_members"]["1"][2]["status"], "reported")
        self.assertEqual(retried["quota_task_keys"][:len(keys)], keys)
        for field in ("round_1_snapshot", "frozen_binding", "round_2_transfer"):
            self.assertEqual(retried[field], self.summary[field])

    def test_round_one_retry_keeps_a_saved_dispatch_on_interrupt(self):
        previous = deepcopy(self.prepare_round_one_retry())
        keys = self.summary["quota_task_keys"][:]
        with patch.object(self.engine, "delegate_subtask", side_effect=KeyboardInterrupt) as delegate:
            cancelled = self.retry()
        gamma = cancelled["round_members"]["1"][2]
        self.assertEqual(cancelled["retry_status"], "cancelled")
        self.assertEqual(gamma["status"], "running")
        self.assertEqual(gamma["attempts"], 2)
        self.assertNotEqual(gamma["task_key"], previous["task_key"])
        self.assertEqual(cancelled["quota_task_keys"], [*keys, gamma["task_key"]])
        self.assertEqual(delegate.call_args.kwargs["spec"].idempotency_key, gamma["task_key"])
