"""Interrupted Council synthesis with real isolated task records and fake CLI workers."""

import io
import json
import re
from contextlib import redirect_stdout
from dataclasses import replace
from pathlib import Path
import subprocess
import sys
from unittest.mock import patch

from oksoko.adapters.fake import FakeScriptStep
from oksoko.cli import main
from oksoko.council import Council, _Coverage, council_outcome
from oksoko.models import utc_now_iso
from test_v068_council_command import CouncilCommandCase, quota


class Interrupted(Exception):
    pass


def decisions(prompt):
    keys = dict.fromkeys(re.findall(r"(?:alpha|beta):F-\d+", prompt))
    return "\n".join(json.dumps({"id": key, "disposition": "accepted"}) for key in keys)


class ChairContinuationTests(CouncilCommandCase):
    def prepare(self, point, *, multiple=False):
        council = Council(self.engine, self.repo)
        run_ids = []

        def handle(request, count):
            if "Synthesize the indexed" in request.prompt:
                return FakeScriptStep(stdout=decisions(request.prompt))
            body = "Evidence within the fixture. " * (42 if multiple else 2)
            return FakeScriptStep(stdout=f"F-01 | solution.txt | low | Review item | fixture\n{body}")

        for worker in self.alpha, self.beta:
            self.enterContext(patch.object(worker, "_dynamic_handler", handle))
        budget = 3600 if multiple else 16000
        self.enterContext(patch("oksoko.council._SYNTHESIS_BYTES", budget))
        stage = council._stage
        receipt = council._store_chair_receipt
        record = _Coverage.record

        def stage_at(*args, **kwargs):
            summary = args[0]
            if point == "before_dispatch" and summary["phase"] == "synthesis":
                raise Interrupted()
            return stage(*args, **kwargs)

        def receipt_at(directory, summary, call, response, save):
            if point == "before_receipt":
                raise Interrupted()
            receipt(directory, summary, call, response, save)
            if point == "after_receipt":
                raise Interrupted()

        def record_at(coverage, index, output, **kwargs):
            if point == "during_decision" and index > 0:
                raise Interrupted()
            return record(coverage, index, output, **kwargs)

        with (patch.object(council, "_stage", side_effect=stage_at),
              patch.object(council, "_store_chair_receipt", side_effect=receipt_at),
              patch("oksoko.council._Coverage.record", new=record_at),
              self.assertRaises(Interrupted)):
            council.run("Review the fixture.", members=["alpha", "beta"], chair="alpha", on_start=run_ids.append)
        return council, run_ids[0], budget

    def test_no_consent_then_one_dispatch_and_no_duplicate(self):
        council, run, _ = self.prepare("before_dispatch")
        before = len(self.alpha.calls)
        pending = council.retry(run)
        self.assertEqual(pending["chair_continuation"], "authorization_required")
        self.assertEqual(len(self.alpha.calls), before)
        with redirect_stdout(io.StringIO()):
            code = main(["council", "retry", run, "--resume-chair", "--project", str(self.repo), "--json"],
                        engine=self.engine)
        self.assertEqual(code, 0)
        self.assertEqual(len(self.alpha.calls), before + 1)
        self.assertTrue(council_outcome(council.read(run))["complete"])
        council.retry(run, resume_chair=True)
        self.assertEqual(len(self.alpha.calls), before + 1)

    def test_possible_dispatch_without_receipt_waits(self):
        council, run, _ = self.prepare("before_receipt")
        before = len(self.alpha.calls)
        result = council.retry(run, resume_chair=True)
        self.assertEqual(result["chair_continuation"], "receipt_unverified")
        self.assertEqual(len(self.alpha.calls), before)
        self.assertFalse(council_outcome(result)["complete"])

    def test_saved_receipt_replays_decisions_without_call(self):
        council, run, _ = self.prepare("after_receipt")
        before = len(self.alpha.calls)
        result = council.retry(run, resume_chair=True)
        self.assertEqual(result["chair_continuation"], "completed")
        self.assertEqual(len(self.alpha.calls), before)
        self.assertEqual(len(result["finding_decision_history"]), 2)
        self.assertTrue(council_outcome(council.read(run))["complete"])

    def test_written_decisions_remain_after_later_packet_interrupt(self):
        council, run, _ = self.prepare("during_decision", multiple=True)
        before = len(self.alpha.calls)
        prior = council.read(run)
        self.assertGreaterEqual(len(prior["synthesis_calls"]), 2)
        result = council.retry(run, resume_chair=True)
        self.assertLessEqual(len(self.alpha.calls) - before, 1)
        self.assertEqual(result["finding_decision_history"][:len(prior["finding_decision_history"])],
                         prior["finding_decision_history"])
        self.assertTrue(council_outcome(council.read(run))["complete"])

    def test_competing_processes_share_one_missing_dispatch(self):
        council, run, budget = self.prepare("before_dispatch")
        location = Path(self.engine.paths.db_file).parent.parent
        src = Path(__file__).resolve().parents[1] / "src"
        script = """
import sys
from pathlib import Path
sys.path[:0] = sys.argv[1:3]
from oksoko.adapters.fake import FakeAdapter, FakeScriptStep
from oksoko.adapters.registry import AdapterRegistry
import oksoko.council as council
from oksoko.config import resolve_paths
from oksoko.core import OksokoEngine
from test_v068_council_command import quota
from test_v0712_council_chair import decisions
_, _, _, repo, state, cid, budget = sys.argv
council._SYNTHESIS_BYTES = int(budget)
alpha = FakeAdapter("alpha", quota_snapshot=quota("alpha"),
                    dynamic_handler=lambda request, _: FakeScriptStep(stdout=decisions(request.prompt), sleep_seconds=.3))
beta = FakeAdapter("beta", quota_snapshot=quota("beta"))
engine = OksokoEngine(paths=resolve_paths(Path(state)), registry=AdapterRegistry([alpha, beta]))
try:
    result = council.Council(engine, Path(repo)).retry(cid, resume_chair=True)
except ValueError as exc:
    if "already running" not in str(exc):
        raise
    print("busy")
else:
    print(result["chair_continuation"], len(alpha.calls))
"""
        launch = [sys.executable, "-B", "-c", script, str(src), str(Path(__file__).parent),
                  str(self.repo), str(location), run, str(budget)]
        processes = [subprocess.Popen(launch, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
                     for _ in range(2)]
        results = []
        try:
            for process in processes:
                out, err = process.communicate(timeout=90)
                self.assertEqual(process.returncode, 0, err)
                results.append(out.strip())
        finally:
            for process in processes:
                if process.poll() is None:
                    process.kill()
                    process.communicate()
        self.assertEqual(results.count("completed 1"), 1, results)
        self.assertTrue(council_outcome(council.read(run))["complete"])

    def test_quota_pause_preserves_accepted_packet_and_resumes_only_missing(self):
        council = Council(self.engine, self.repo)
        chair_requests = []

        def handler(request, count):
            if "Synthesize the indexed" not in request.prompt:
                return FakeScriptStep(stdout="F-01 | solution.txt | low | Review item | fixture\n" + "Evidence. " * 130)
            chair_requests.append(request.prompt)
            if len(chair_requests) == 3:
                return FakeScriptStep(returncode=1, stderr="rate limit exceeded")
            return FakeScriptStep(stdout=decisions(request.prompt))

        for worker in self.alpha, self.beta:
            self.enterContext(patch.object(worker, "_dynamic_handler", handler))
        with patch("oksoko.council._SYNTHESIS_BYTES", 2900):
            stopped = council.run("Review", members=["alpha", "beta"], chair="alpha")
            self.assertEqual(stopped["stop_code"], "quota_wait", stopped.get("reason"))
            self.assertEqual(len(chair_requests), 3)
            previous = stopped["finding_decision_history"]
            self.assertTrue(any(row.get("disposition") == "accepted" for row in previous))
            self.alpha.set_quota_snapshot(replace(quota("alpha"), confidence="high", source="fixture",
                                                 observed_at=utc_now_iso()))
            self.engine.recover_quota("alpha", confirmed=True, reason="synthetic_reset")
            resumed = council.retry(stopped["id"], resume_chair=True)
            self.assertEqual(len(chair_requests), 4, resumed.get("chair_continuation"))
            self.assertEqual(chair_requests[2], chair_requests[3])
            self.assertEqual(resumed["finding_decision_history"][:len(previous)], previous)
            self.assertTrue(council_outcome(council.read(stopped["id"]))["complete"])

    def test_initial_synthesis_does_not_resend_after_an_authorized_unverified_attempt(self):
        council = Council(self.engine, self.repo)
        calls = []

        def worker(request, _):
            if "Synthesize the indexed" in request.prompt:
                calls.append(request.prompt)
                return FakeScriptStep(returncode=1, stderr="connection closed")
            return FakeScriptStep(stdout="F-01 | solution.txt | low | Review item | fixture")

        with (patch.object(self.alpha, "_dynamic_handler", worker),
              patch.object(self.beta, "_dynamic_handler", worker)):
            summary = council.run("Review.", members=["alpha", "beta"], chair="alpha")
            self.assertEqual(summary["chair_continuation"], "delivery_uncertain")
            self.assertEqual(len(calls), 1)
            retried = council.retry(summary["id"], resume_chair=True)
        self.assertEqual(retried["chair_continuation"], "delivery_uncertain")
        self.assertEqual(len(calls), 1)
