"""Offline coverage for delegated work attribution across the public entry points."""

from __future__ import annotations

import io
import json
import os
import sys
import tempfile
import threading
import unittest
from contextlib import redirect_stderr, redirect_stdout
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

import test_v04_panel_i18n_modes as panel_fixture
from oksoko.adapters.base import BoundedJsonObserver
from oksoko.adapters.codex import CodexTurnEvidence
from oksoko.adapters.fake import FakeScriptStep
from oksoko.cli import main as cli_main
from oksoko.core import SubtaskSpec
from oksoko.mcp_server import OksokoMCPServer
from oksoko.models import Availability, Mode, QuotaSnapshot, QuotaWindow
from oksoko.panel_i18n import check_catalogs, get_catalog
from oksoko.runner import capture_terminal_report


class WhoDidTheWorkTests(unittest.TestCase):
    def setUp(self):
        panel_fixture.PanelI18nModesTests.setUp(self)
        self.enqueue_plan()

    def enqueue_plan(self):
        self.adapter.enqueue(FakeScriptStep(stdout=json.dumps({"steps": ["Compare cost", "Compare quality"]})))

    request = panel_fixture.PanelI18nModesTests.request
    project = panel_fixture.PanelI18nModesTests.project

    def submit(self, **kwargs):
        work = self.server.work
        job = work.submit(None, {"mode": "analysis", "text": "Compare these approaches", "request_id": "summary",
                                 **kwargs})
        return job["id"], work._claim()

    def complete(self, **kwargs):
        job_id, claimed = self.submit(**kwargs)
        self.server.work._run(claimed)
        job = self.server.work.get(job_id)
        self.assertEqual(job["status"], "succeeded", job)
        return job

    def test_missing_fields_and_legacy_history_are_unknown(self):
        job = self.complete()
        with self.engine.store.transaction() as db:
            db.execute("DROP TABLE attempt_attribution")
        rows = self.server.work.get(job["id"])["who_did_the_work"]
        self.assertEqual([row["subtask"] for row in rows], [0, 1, 2])
        for row in rows:
            self.assertEqual(row["profile"], "fixture")
            for key in ("model", "effort", "input_tokens", "output_tokens"):
                self.assertEqual(row[key], "unknown")
            attempt, = row["attempts"]
            self.assertEqual(attempt["account_quota_observations"], [
                {"kind": "account_quota_observation", "phase": phase, "observed_at": None, "windows": []}
                for phase in ("before", "after")
            ])

    def test_confirmed_retries_and_switches_keep_attempt_specific_evidence(self):
        parse_output = self.adapter.parse_output

        def reported(proc):
            return replace(parse_output(proc), raw_metadata={
                "model": "reported-model", "reasoning_effort": "high",
                "input_tokens": 0, "output_tokens": 13,
            })

        with patch.object(self.adapter, "parse_output", side_effect=reported):
            job = self.complete()
        first, _ = self.server.work.completed_stage(job["id"], "team")["worker_results"]
        task_id = first["task_id"]
        with self.engine.store.transaction() as db:
            db.execute("UPDATE attempts SET attempt_number = 5 WHERE task_id = ?", (task_id,))
            db.executemany(
                """INSERT INTO attempts (attempt_id, task_id, session_id, provider, attempt_number, status,
                   started_at, finished_at, model, effort, launch_authorized, launch_acknowledged)
                   SELECT ?, task_id, session_id, ?, ?, ?, started_at, finished_at, 'older-model', 'low', ?, ?
                   FROM attempts WHERE task_id = ? AND attempt_number = 5""",
                [
                    ("refused", "unused", 1, "not_started", 0, 0, task_id),
                    ("retry-1", "other", 2, "failed", 1, 1, task_id),
                    ("retry-2", "other", 3, "failed", 1, 1, task_id),
                    ("unconfirmed", "unused", 4, "launch_uncertain", 1, 0, task_id),
                ],
            )
            db.execute("INSERT INTO attempt_attribution (attempt_id, report) VALUES (?, ?)",
                       ("retry-1", json.dumps({"input_tokens": 7, "output_tokens": True})))
        worker = self.server.work.get(job["id"])["who_did_the_work"][1]
        self.assertEqual((worker["profile"], worker["model"], worker["effort"]), ("fixture", "reported-model", "high"))
        attempts = worker["attempts"]
        self.assertEqual([(a["number"], a["retry"], a["provider_switch"]) for a in attempts],
                         [(2, False, False), (3, True, False), (5, True, True)])
        self.assertEqual([(a["input_tokens"], a["output_tokens"]) for a in attempts],
                         [(7, "unknown"), ("unknown", "unknown"), (0, 13)])

    def test_running_work_and_frozen_quota_observations_through_panel(self):
        store = self.engine.store
        now = datetime.now(timezone.utc)
        reset = (now + timedelta(hours=1)).isoformat()
        before = QuotaSnapshot("fixture", Availability.AVAILABLE, observed_at=(now - timedelta(seconds=5)).isoformat(),
                               windows=(QuotaWindow("five-hour", remaining_pct=82, reset_at=reset),))
        after = replace(before, observed_at=(now - timedelta(seconds=1)).isoformat(),
                        windows=(QuotaWindow("five-hour", remaining_pct=76, reset_at=reset),))
        self.adapter.set_quota_snapshot(before)
        job_id, claimed = self.submit()
        path = "/api/work/" + job_id
        seen = []
        lock = threading.Lock()
        finish = store.record_attempt_finish

        def inspect_open_worker(attempt_id, **options):
            with store.transaction() as db:
                row = db.execute(
                    """SELECT task.parent_task_id FROM tasks AS task JOIN attempts USING (task_id)
                       WHERE attempt_id = ?""", (attempt_id,),
                ).fetchone()
            if row["parent_task_id"] is not None:
                with lock:
                    if not seen:
                        seen.append(self.request("GET", path)[:2])
                        store.save_quota_snapshot(after)
            return finish(attempt_id, **options)

        with patch.object(store, "record_attempt_finish", side_effect=inspect_open_worker):
            self.server.work._run(claimed)
        (status, data), = seen
        self.assertEqual(status, 200, data)
        self.assertEqual(data["job"]["status"], "running")
        self.assertTrue(any(attempt["status"] == "running"
                            for row in data["job"]["who_did_the_work"] for attempt in row["attempts"]))
        store.save_quota_snapshot(replace(after, windows=()))
        with (
            patch.object(self.engine, "refresh_quotas", side_effect=AssertionError("Unexpected refresh")),
            patch.object(self.adapter, "probe_quota", side_effect=AssertionError("Unexpected probe")),
        ):
            detail = path + "?include=who_did_the_work"
            self.assertEqual(self.request("GET", detail, auth=False)[0], 401)
            code, payload, _ = self.request("GET", detail)
            self.assertEqual(code, 200, payload)
            self.assertEqual(self.request("GET", path)[1]["job"]["who_did_the_work"], payload["who_did_the_work"])
        observations = [attempt["account_quota_observations"]
                        for row in payload["who_did_the_work"][1:] for attempt in row["attempts"]]
        self.assertIn([
            {"kind": "account_quota_observation", "phase": phase, "observed_at": snapshot.observed_at,
             "windows": [{"name": "five-hour", "remaining_pct": percent, "reset_at": reset}]}
            for phase, snapshot, percent in (("before", before, 82), ("after", after, 76))
        ], observations)

    def test_panel_html_and_translations(self):
        for path in ("/", "/projects"):
            code, body, _ = self.request("GET", path, auth=False)
            self.assertEqual(code, 200)
            self.assertIn(b'<script type="module" src="/app/js/app.js"></script>', body)
        code, body, _ = self.request("GET", "/app/js/views/projects.js", auth=False)
        self.assertEqual(code, 200)
        self.assertIn(b"who_did_the_work", body)
        code, body, _ = self.request("GET", "/work-attribution.js", auth=False)
        self.assertEqual(code, 200)
        for part in (b"node('details')", b"node('summary'", b"reported_input_tokens", b"reported_output_tokens",
                     b"observation.phase", b"recorded_reset"):
            self.assertIn(part, body)
        check_catalogs()
        for lang, heading, quota_word in (("en", "Who did the work?", "observation"),
                                          ("tr", "İşi kim yaptı?", "gözlemi")):
            catalog = get_catalog(lang)
            self.assertEqual(catalog["panel.who_did_the_work"], heading)
            for key in ("panel.quota_before", "panel.quota_after"):
                self.assertIn(quota_word, catalog[key])

    def test_project_panel_exposes_managed_team_attribution(self):
        project = self.project("project-team")
        outcome = self.engine.run_managed_task(
            project_path=Path(project.canonical_path), prompt="Review the project",
            mode=Mode.TEAM, subtasks=[SubtaskSpec("Check the assumptions")],
        )
        code, payload, _ = self.request("GET", f"/api/projects/{project.project_id}")
        self.assertEqual(code, 200, payload)
        parent = next(job for job in payload["jobs"] if job["id"] == outcome.task.task_id)
        coordinator, worker = parent["who_did_the_work"]
        self.assertEqual((coordinator["subtask"], worker["subtask"], worker["profile"]), (0, 1, "fixture"))

    def test_cli_and_scoped_mcp_status_include_the_summary(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        project = root / "owner-project"
        project.mkdir()
        (project / "README.md").write_text("Fixture project.", encoding="utf-8")
        self.engine.init_project(project)
        work = self.server.work
        work.folders.root = root
        self.enterContext(patch.dict(os.environ, {"OKSOKO_WEB_PROJECT_ROOT": str(root)}))
        client = OksokoMCPServer(self.engine, bound_project_path=project, external_workflows=True,
                                 external_owner_fingerprint="a" * 64)
        client.handle_message({"jsonrpc": "2.0", "id": 1, "method": "initialize"})

        def mcp(action, **arguments):
            response = client.handle_message({
                "jsonrpc": "2.0", "id": 2, "method": "tools/call",
                "params": {"name": "oksoko_work_" + action, "arguments": arguments},
            })["result"]
            self.assertFalse(response["isError"], response)
            return json.loads(response["content"][0]["text"])

        def cli(*args):
            output = io.StringIO()
            with redirect_stdout(output):
                code = cli_main(["--json", "--project", str(project), "work", *args], engine=self.engine)
            self.assertEqual(code, 0)
            return json.loads(output.getvalue())

        prompt = "Compare these approaches"
        job = mcp("submit", mode="analysis", text=prompt, request_id="summary")
        work._run(work._claim())
        for prefix in ([], ["--project", str(project)]):
            output, errors = io.StringIO(), io.StringIO()
            with redirect_stdout(output), redirect_stderr(errors):
                code = cli_main(["--json", *prefix, "work", "status", job["id"]], engine=self.engine)
            self.assertEqual(code, 1)
            self.assertEqual(output.getvalue(), "")
            self.assertEqual(errors.getvalue().strip(), "oksoko error: Job not found.")

        self.enqueue_plan()
        local = cli("submit", "--mode", "analysis", "--request-id", "summary", prompt)
        self.assertNotEqual(local["id"], job["id"])
        work._run(work._claim())
        result = cli("status", local["id"])
        self.assertEqual(result["status"], "succeeded", result)
        summary = result["who_did_the_work"]
        self.assertEqual(len(summary), 3)
        self.assertEqual([row["subtask"] for row in summary], [0, 1, 2])
        remote = mcp("status", job_id=job["id"])
        self.assertEqual(remote["status"], "succeeded", remote)
        self.assertEqual(remote["who_did_the_work"], summary)

    def test_validated_native_output_preserves_split_token_counts(self):
        terminal = {"model": "wire-model", "usage": {"input_tokens": 0, "output_tokens": 5}}
        codex = "\n".join(json.dumps(event) for event in [
            {"type": "thread.started", "thread_id": "fixture"},
            {"type": "item.completed", "item": {"type": "agent_message", "text": "x" * 2000}},
            {"type": "turn.completed", **terminal},
        ])
        claude = json.dumps({"type": "result", "subtype": "success", "is_error": False, "result": "x" * 2000,
                             **terminal})
        for output, observer in ((codex, CodexTurnEvidence()), (claude, BoundedJsonObserver("claude"))):
            with self.subTest(observer=type(observer).__name__), capture_terminal_report(True) as report:
                result = self.engine.runner.run([sys.executable, "-c", "import sys; print(sys.argv[1])", output],
                                                cwd=self.engine.paths.state_dir, stdout_observer=observer,
                                                capture_limit_bytes=1024)
                self.assertTrue(result.stdout_truncated)
                self.assertEqual(report, {"model": "wire-model", "input_tokens": 0, "output_tokens": 5})
