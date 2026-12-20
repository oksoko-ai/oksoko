"""Reconstruct the old eight-member interruption using lengths, not report bodies."""

import copy
import json
from pathlib import Path
from unittest.mock import patch

from oksoko.adapters.fake import FakeAdapter
from oksoko.council import Council, council_outcome
from test_v068_council_command import CouncilCommandCase, quota
from test_v071_council_round2 import _PART

LENGTHS = (7715, 7883, 8501, 7325, 6396, 8592, 4464, 7772)
NAMES = ("alpha", "beta", "gamma", "delta", "epsilon", "zeta", "eta", "theta")


class HistoricalCouncilTests(CouncilCommandCase):
    def exercise(self, stops, action):
        for name in NAMES[3:]:
            self.engine.registry.register(FakeAdapter(name, quota_snapshot=quota(name)))
        self.engine.init_project(self.repo, allowed_providers=list(NAMES))
        council = Council(self.engine, self.repo)
        calls = []
        injected = set()
        quota_rows = self.engine.store.list_quota_measurements
        bodies = {name: f"Synthetic report {number}. ".ljust(size, "x")
                  for number, (name, size) in enumerate(zip(NAMES, LENGTHS), 1)}

        def delegate(*args, spec, **kwargs):
            prompt = spec.description
            calls.append(spec.provider if _PART.search(prompt) else "review")
            sequence = len(calls)
            task = f"fixture-task-{sequence}"
            if "Synthesize" in prompt:
                self.fail("A historical source-incomplete run reached the chair")
            store = self.engine.store
            moment = "2026-01-01T00:00:00+00:00"
            receipt = f"synthetic-quota-{sequence:03d}"
            store.record_quota_measurement(receipt, task_id=task, parent_task_id=None, profile_id=spec.provider,
                                           provider=spec.provider, quota_pool=None, before=None, started_at=moment)
            store.finish_quota_measurement(receipt, after=None, outcome="succeeded", finished_at=moment)
            if match := _PART.search(prompt):
                row = json.loads(match[1])
                source = int(row["part"].split(":")[0][3:])
                if stops.get(spec.provider) == source and spec.provider not in injected:
                    injected.add(spec.provider)
                    row["sha256"] = "0" * 61
                row["rationale"] = "Synthetic assessment of the supplied report."
                output = json.dumps(row)
            else:
                output = bodies[spec.provider]
            return {"task_id": task, "status": "succeeded", "final_message": output}

        with (patch("oksoko.council.SOURCE_EVALUATION_VERSION", 1),
              patch("oksoko.council._ROUND_CONTEXT_BYTES", 16000),
              patch.object(council, "_eligible", side_effect=lambda names, **_: (names, {})),
              patch.object(self.engine, "delegate_subtask", side_effect=delegate)):
            initial = council.run("Synthetic historical council.", members=list(NAMES), chair="alpha", rounds=2)
            self.assertEqual(initial["round_2_transfer"]["version"], 1)
            self.assertEqual(len(initial["round_2_transfer"]["parts"]), 8)
            self.assertEqual(len(initial["round_reports"]["1"]), 8)
            self.assertEqual(len(initial["round_reports"]["2"]), 6)
            if stops == {"alpha": 3, "delta": 6}:
                self.assertEqual(len(initial["quota_task_keys"]), 65)
                self.assertEqual(sum(part["evaluation"] == "evaluated" for member in initial["round_members"]["2"]
                                     for part in member["round_2_parts"].values()), 55)
            directory = Path(initial["directory"])
            initial["decisions"] = [{"id": f"synthetic-decision-{i}"} for i in range(38)]
            initial["decision_reviews"] = [{"id": f"synthetic-review-{i}"} for i in range(10)]
            initial.pop("source_review_contract")
            initial["review_binding"] = council._review_binding(initial)
            if action == "uncertain":
                alpha = initial["round_members"]["2"][0]
                part = next(row for row in alpha["round_2_parts"].values() if row["evaluation"] == "missing")
                part["delivery"] = "uncertain"
            council._save_summary(directory, initial)
            old_reports = copy.deepcopy(initial["round_reports"])
            old_bytes = {file.name: file.read_bytes() for file in directory.glob("*.md")}
            old_quota = {row["attempt_id"]: row for row in quota_rows()}
            before = len(calls)
            cid = initial["id"]
            if action == "uncertain":
                with self.assertRaisesRegex(ValueError, "delivery is unverified"):
                    council.retry(cid, retry_held="alpha")
            elif action == "one":
                first = initial["round_members"]["2"][0]
                part_id = next(key for key, item in first["round_2_parts"].items() if item["evaluation"] == "missing")
                council.retry(cid, retry_held="alpha", retry_part=part_id)
            else:
                for name in stops:
                    council.retry(cid, retry_held=name)
                self.assertTrue(council.read(cid)["round_2_complete"])
            final = council.retry(cid, resume_chair=True)
            self.assertFalse(council_outcome(final)["complete"])
            self.assertEqual(final["decisions"], initial["decisions"])
            self.assertEqual(final["decision_reviews"], initial["decision_reviews"])
            self.assertEqual(final["round_reports"]["1"], old_reports["1"])
            self.assertEqual(final["round_reports"]["2"][:6], old_reports["2"])
            self.assertTrue(all((directory / file).read_bytes() == body for file, body in old_bytes.items()))
            current = {row["attempt_id"]: row for row in quota_rows()}
            self.assertEqual({key: current[key] for key in old_quota}, old_quota)
            self.assertEqual(calls[before:], ["alpha"] * calls[before:].count("alpha")
                             + ["delta"] * calls[before:].count("delta"))
            return calls[before:]

    def test_original_nine_member_calls_and_no_chair(self):
        self.assertEqual(self.exercise({"alpha": 3, "delta": 6}, "all"), ["alpha"] * 6 + ["delta"] * 3)

    def test_one_part_only(self):
        self.assertEqual(self.exercise({"alpha": 3, "delta": 6}, "one"), ["alpha"])

    def test_uncertain_delivery_has_zero_calls(self):
        self.assertEqual(self.exercise({"alpha": 3, "delta": 6}, "uncertain"), [])

    def test_fourth_part_stop(self):
        self.assertEqual(len(self.exercise({"alpha": 4, "delta": 4}, "all")), 10)

    def test_final_part_stop(self):
        self.assertEqual(len(self.exercise({"alpha": 8, "delta": 8}, "all")), 2)
