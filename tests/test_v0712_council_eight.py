"""Eight-member controlled Council with source receipts and audited chair dispatch."""

from dataclasses import replace
import io
import json
import re
from contextlib import redirect_stdout
from unittest.mock import patch

from oksoko.adapters.fake import FakeAdapter, FakeScriptStep
from oksoko.cli import main
from oksoko.council import Council, council_outcome
from test_v068_council_command import CouncilCommandCase, quota
from test_v0712_council_sources import turn
from test_v071_council_round2 import _PART, answer, evaluation_for_prompt

NAMES = ("alpha", "beta", "gamma", "delta", "epsilon", "zeta", "eta", "theta")


class EightMemberCouncilTests(CouncilCommandCase):
    def test_source_reviews_and_interrupted_synthesis_finish_without_replay(self):
        council = Council(self.engine, self.repo)
        store = self.engine.store
        names = NAMES
        dispatches = []
        hit = []
        receipt = council._store_chair_receipt
        proof = turn("cat -- solution.txt", stdout="original\n").output_summary(4096).metadata["source_reads"]

        def observed(parse):
            def parse_output(process, *args, **kwargs):
                result = parse(process, *args, **kwargs)
                if result.ok and '"SOURCE_REVIEW"' in result.output_text:
                    return replace(result, raw_metadata={**result.raw_metadata, "source_reads": proof})
                return result
            return parse_output

        def handler(name):
            finding = f"F-01 | solution.txt | low | Review by {name} | fixture\n"
            basis = json.dumps({"type": "SOURCE_REVIEW", "path": "solution.txt", "observation": "Fixture."})
            body = (finding + basis + "\n").ljust(7700, "x")

            def handle(request, count):
                prompt = request.prompt
                if _PART.search(prompt):
                    dispatches.append(("round_2", name))
                    return FakeScriptStep(stdout=answer(evaluation_for_prompt(prompt)))
                if "Synthesize the indexed" in prompt:
                    dispatches.append(("chair", name))
                    ids = dict.fromkeys(re.findall(r"r[12]-\d+:(?:F-01|SEG-1)", prompt))
                    result = "\n".join(json.dumps({"id": key, "disposition": "accepted"}) for key in ids)
                    return FakeScriptStep(stdout=result or "Index received")
                dispatches.append(("round_1", name))
                return FakeScriptStep(stdout=body)
            return handle

        for name in names:
            adapter = FakeAdapter(name, quota_snapshot=quota(name), dynamic_handler=handler(name))
            adapter.supports_source_read_receipt = True
            self.enterContext(patch.object(adapter, "parse_output", side_effect=observed(adapter.parse_output)))
            self.engine.registry.register(adapter)
        self.engine.init_project(self.repo, allowed_providers=list(names))
        run_id = []

        def interrupt(directory, summary, call, response, save):
            receipt(directory, summary, call, response, save)
            if not call["index_only"] and not hit:
                hit.append(response[0])
                raise InterruptedError("Fixture interruption at the first evidence receipt")

        with (patch("oksoko.council._ROUND_CONTEXT_BYTES", 62000),
              patch.object(council, "_store_chair_receipt", side_effect=interrupt),
              self.assertRaises(InterruptedError)):
            council.run("Source files: solution.txt\nInspect the fixture.", members=list(names), chair="alpha",
                        rounds=2, on_start=run_id.append)
        saved = council.read(run_id[0])
        self.assertEqual(len(saved["round_2_transfer"]["parts"]), 2)
        self.assertEqual(sum(stage == "round_1" for stage, _ in dispatches), 8)
        self.assertEqual(sum(stage == "round_2" for stage, _ in dispatches), 16)
        self.assertTrue(all(member["source_review"]["status"] == "verified" for member in saved["members"]))
        completed_task = hit[0]
        self.assertEqual(store.count_attempts(completed_task), 1)
        with patch("oksoko.council._ROUND_CONTEXT_BYTES", 62000):
            for _ in range(saved["synthesis_packets"]):
                result = council.retry(saved["id"], resume_chair=True)
                if result["chair_continuation"] == "completed":
                    break
            else:
                self.fail(result["chair_continuation"])
        self.assertEqual(store.count_attempts(completed_task), 1)
        report = council.read(saved["id"])
        self.assertTrue(council_outcome(report)["complete"], report.get("missing_findings"))
        self.assertEqual(sum(stage == "chair" for stage, _ in dispatches), report["synthesis_packets"])
        self.assertEqual(sum(stage != "chair" for stage, _ in dispatches), 24)
        with redirect_stdout(io.StringIO()):
            status = main(["council", "status", saved["id"], "--strict", "--project", str(self.repo)],
                          engine=self.engine)
        self.assertEqual(status, 0)
