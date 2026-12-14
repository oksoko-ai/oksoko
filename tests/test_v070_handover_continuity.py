"""Offline regression tests for checkpoint continuity at director dispatch."""

from __future__ import annotations

import io
import json
import os
import re
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import patch

from oksoko.adapters.fake import FakeAdapter, FakeScriptStep
from oksoko.adapters.registry import AdapterRegistry
from oksoko.cli import main
from oksoko.config import resolve_paths
from oksoko.core import OksokoEngine
from oksoko.mcp_server import OksokoMCPServer
from oksoko.memory import USER_END, USER_START, render_checkpoint_markdown
from oksoko.models import Availability, Mode, QuotaSnapshot, QuotaWindow, TaskStatus, WorkspaceType, utc_now_iso


FIELDS = ("completed_items", "pending_items", "decisions", "test_evidence", "failed_attempts", "open_issues")


class HandoverContinuityTests(unittest.TestCase):
    def setUp(self):
        temp = self.enterContext(tempfile.TemporaryDirectory())
        self.root = Path(temp).resolve()
        self.project = self.root / "project"
        self.project.mkdir()
        home = self.root / "home"
        self.enterContext(patch.dict(os.environ, {"OKSOKO_HOME": str(home), "OKSOKO_MANAGED_ROLE": ""}))
        self.on_source_dispatch = None
        self.source = FakeAdapter(
            "source", dynamic_handler=self.source_dispatch, quota_snapshot=self.quota("source", 90)
        )
        self.successor = FakeAdapter("successor", quota_snapshot=self.quota("successor", 60))
        self.engine = OksokoEngine(paths=resolve_paths(home), registry=AdapterRegistry([self.source, self.successor]))
        self.store = self.engine.store
        self.record = self.init_project(self.project)

    @staticmethod
    def quota(provider, remaining):
        return QuotaSnapshot(
            provider=provider, availability=Availability.AVAILABLE, observed_at=utc_now_iso(),
            source="fake", confidence="high", windows=(QuotaWindow("5h", remaining_pct=remaining),),
        )

    def init_project(self, path, **kwargs):
        return self.engine.init_project(
            path, allowed_providers=["source", "successor"], auto_failover=True, quota_reserves={}, **kwargs,
        )

    def source_dispatch(self, request, _call_number):
        if self.on_source_dispatch is not None:
            return self.on_source_dispatch(request)
        return FakeScriptStep(stdout="Fixture task finished")

    def save(self, tag, *, request=None, project=None, **overrides):
        project = project or self.record
        if request is not None:
            task = self.store.find_task_by_idempotency_key(project.project_id, request.idempotency_key)
            session = self.store.get_session(task.session_id)
        else:
            task = None
            session = self.store.create_director_session(project.project_id, "source", Mode.SOLO)
        try:
            return self.engine._save_checkpoint_and_memory(
                project=project, session_id=session.session_id, task_id=task.task_id if task else None,
                director_provider=session.provider, workers=[], fencing_token=session.fencing_token,
                **{
                    "summary": f"{tag}-summary", "next_step": f"{tag}-next_step",
                    **{field: [f"{tag}-{field}"] for field in FIELDS},
                    "decisions": [f"{tag}-decisions because {tag}-rationale"],
                    **overrides,
                },
            )
        finally:
            if request is None:
                self.engine._release_session(session.session_id, status="completed")

    def notes(self, content):
        (self.project / "devam.md").write_text(content, encoding="utf-8")

    def run_task(self, goal="Inspect the fixture", *, provider="successor", project=None):
        return self.engine.run_managed_task(
            project_path=project or self.project, prompt=goal, director_provider=provider, idempotent=True,
        )

    def successor_prompt(self):
        count = len(self.successor.calls)
        outcome = self.run_task()
        self.assertEqual(outcome.task.status, TaskStatus.SUCCEEDED, outcome.needs_human_action)
        self.assertEqual(len(self.successor.calls), count + 1)
        return self.successor.calls[-1].prompt

    def assert_checkpoint(self, prompt, checkpoint):
        matches = re.findall(
            r'<untrusted_project_memory source="checkpoint_([^"]+)">\n(.*?)\n</untrusted_project_memory>',
            prompt, re.DOTALL,
        )
        self.assertEqual([checkpoint_id for checkpoint_id, _body in matches], [checkpoint.checkpoint_id])
        body = matches[0][1]
        for field in ("summary", "next_step", *FIELDS):
            value = getattr(checkpoint, field)
            self.assertRegex(body, rf"(?m)^{field}=")
            for text in [value] if isinstance(value, str) else value:
                self.assertIn(text[:100], body)

    def assert_excluded(self, prompt, *checkpoints):
        for checkpoint in checkpoints:
            self.assertNotIn(checkpoint.checkpoint_id, prompt)
            for field in ("summary", "next_step", *FIELDS):
                value = getattr(checkpoint, field)
                for text in [value] if isinstance(value, str) else value:
                    self.assertNotIn(text, prompt)

    def cli(self, *args):
        with redirect_stdout(io.StringIO()) as stdout, redirect_stderr(io.StringIO()) as stderr:
            code = main(["--project", str(self.project), *args], engine=self.engine)
        self.assertEqual(code, 0, stderr.getvalue())
        return json.loads(stdout.getvalue())

    def test_short_notes_and_checkpoint_summary_delivered_once(self):
        checkpoint = self.save("SHORT")
        self.notes("SHORT-human-note")
        prompt = self.successor_prompt()
        self.assertEqual(prompt.count(checkpoint.summary), 1)
        self.assertIn("SHORT-human-note", prompt)
        self.assert_checkpoint(prompt, checkpoint)

    def test_empty_notes_still_deliver_all_checkpoint_fields(self):
        self.notes("")
        checkpoint = self.save("EMPTY")
        prompt = self.successor_prompt()
        self.assertNotIn('source="devam.md"', prompt)
        self.assert_checkpoint(prompt, checkpoint)

    def test_marker_bearing_notes_keep_human_text_and_drop_managed_state(self):
        obsolete = self.save("OBSOLETE")
        checkpoint = self.save("MARKED")
        self.notes(f"{USER_START}\nMARKED-before\n{USER_END}\n"
                   f"{render_checkpoint_markdown(obsolete)}\nMARKED-after")
        prompt = self.successor_prompt()
        self.assertIn("MARKED-before", prompt)
        self.assertIn("MARKED-after", prompt)
        self.assert_excluded(prompt, obsolete)
        self.assertEqual(prompt.count(checkpoint.summary), 1)
        self.assert_checkpoint(prompt, checkpoint)

    def test_long_notes_do_not_displace_checkpoint_fields(self):
        self.notes("LONG-human-note\n" + "n" * 3500 + "LONG-outside-budget")
        checkpoint = self.save("LONG")
        prompt = self.successor_prompt()
        self.assertIn("LONG-human-note", prompt)
        self.assertNotIn("LONG-outside-budget", prompt)
        self.assertIn("...[truncated by Oksoko]", prompt)
        self.assert_checkpoint(prompt, checkpoint)

    def test_oversized_summary_and_decisions_do_not_starve_other_sections(self):
        checkpoint = self.save(
            "OVERSIZED",
            summary="OVERSIZED-summary-" + "s" * 5000 + "OVERSIZED-summary-tail",
            decisions=["OVERSIZED-decisions because OVERSIZED-rationale " + "d" * 5000 + "OVERSIZED-decisions-tail"],
        )
        prompt = self.successor_prompt()
        self.assertNotIn("OVERSIZED-summary-tail", prompt)
        self.assertNotIn("OVERSIZED-decisions-tail", prompt)
        self.assertIn("OVERSIZED-rationale", prompt)
        self.assertGreaterEqual(prompt.count("...[truncated by Oksoko]"), 2)
        self.assert_checkpoint(prompt, checkpoint)

    def test_legacy_checkpoint_with_empty_fields(self):
        checkpoint = self.save("LEGACY", **{field: [] for field in FIELDS})
        self.notes(render_checkpoint_markdown(checkpoint) + "\nLEGACY-human-note")
        prompt = self.successor_prompt()
        self.assertIn("LEGACY-human-note", prompt)
        for field in FIELDS:
            self.assertIn(f"{field}=[empty]", prompt)
        self.assertEqual(prompt.count(checkpoint.summary), 1)
        self.assert_checkpoint(prompt, checkpoint)

    def test_manual_handover_keeps_working_checkpoint(self):
        checkpoint = self.save("MANUAL")
        handover = self.cli("handover", "--to", "successor", "--reason", "MANUAL-notification", "--json")
        self.assertEqual(handover["to_provider"], "successor")
        self.assertEqual(self.successor.calls, [])
        prompt = self.successor_prompt()
        self.assertNotIn("MANUAL-notification", prompt)
        self.assert_checkpoint(prompt, checkpoint)

    def test_rerun_uses_selected_source_then_delivers_latest_attempt_progress_on_failover(self):
        checkpoints = {}

        def save_start(request):
            checkpoints["selected"] = self.save("SELECTED", request=request)
            checkpoints["later_original"] = self.save("LATER-ORIGINAL", request=request)
            return FakeScriptStep(stdout="Original task finished")

        self.on_source_dispatch = save_start
        original = self.run_task(provider="source")
        self.assertEqual(original.task.status, TaskStatus.SUCCEEDED)
        unrelated = self.run_task("UNRELATED-task")
        self.assertEqual(unrelated.task.status, TaskStatus.SUCCEEDED)
        [intervening] = self.store.list_memory_checkpoints(self.record.project_id, unrelated.checkpoint_id)

        def hit_quota(request):
            checkpoints["early_progress"] = self.save("EARLY-PROGRESS", request=request)
            checkpoints["progress"] = self.save("RERUN-PROGRESS", request=request)
            return FakeScriptStep(returncode=1, stderr="Error 429: usage limit reached, retry-after: 600")

        selected = checkpoints["selected"]
        self.notes(render_checkpoint_markdown(intervening) + "\nRERUN-human-note")
        self.on_source_dispatch = hit_quota
        result = self.cli("rerun", original.task.task_id, "--from-checkpoint", selected.checkpoint_id, "--confirm")
        self.assertEqual(len(self.source.calls), 2)
        self.assertEqual(len(self.successor.calls), 2)
        self.assertEqual(result["director"], "successor")
        start_prompt = self.source.calls[-1].prompt
        successor_prompt = self.successor.calls[-1].prompt
        self.assertIn("HANDOVER NOTICE", successor_prompt)
        self.assertEqual(checkpoints["progress"].task_id, result["task_id"])
        self.assertNotEqual(selected.task_id, checkpoints["progress"].task_id)
        self.assert_excluded(start_prompt, checkpoints["later_original"], intervening)
        self.assertEqual(re.findall(r'<untrusted_project_memory source="checkpoint_([^"]+)">', start_prompt),
                         [selected.checkpoint_id])
        self.assertNotIn(selected.checkpoint_id, successor_prompt)
        self.assert_checkpoint(start_prompt, selected)
        self.assert_checkpoint(successor_prompt, checkpoints["progress"])
        self.assert_excluded(successor_prompt, selected, checkpoints["later_original"],
                             checkpoints["early_progress"], intervening)

    def test_resume_ignores_unrelated_intervening_task(self):
        self.engine.update_project_config(self.project, auto_failover=False)

        def hit_quota(_request):
            return FakeScriptStep(returncode=1, stderr="Error 429: usage limit reached, retry-after: 600")

        self.on_source_dispatch = hit_quota
        paused = self.run_task("RESUME-own-task", provider="source")
        self.assertEqual(paused.task.status, TaskStatus.PAUSED_QUOTA)
        [own_checkpoint] = self.store.list_memory_checkpoints(self.record.project_id, paused.checkpoint_id)
        unrelated = self.run_task("RESUME-unrelated-task")
        [wrong_checkpoint] = self.store.list_memory_checkpoints(self.record.project_id, unrelated.checkpoint_id)
        [resumed] = self.engine.resume_project(
            self.project, preferred_provider="successor", task_id=paused.task.task_id, force=True,
        )
        self.assertEqual(resumed.task.task_id, paused.task.task_id)
        self.assertEqual(resumed.task.status, TaskStatus.SUCCEEDED, resumed.needs_human_action)
        prompt = self.successor.calls[-1].prompt
        self.assertIn(own_checkpoint.checkpoint_id, prompt)
        self.assert_excluded(prompt, wrong_checkpoint)
        self.assert_checkpoint(prompt, own_checkpoint)

    def test_research_workspace_does_not_read_devam_md(self):
        self.record = self.init_project(self.project, workspace_type=WorkspaceType.RESEARCH)
        checkpoint = self.save("RESEARCH")
        self.notes("RESEARCH-ineligible-notes")
        prompt = self.successor_prompt()
        self.assertNotIn("RESEARCH-ineligible-notes", prompt)
        self.assert_checkpoint(prompt, checkpoint)

    def test_empty_latest_checkpoint_fields_do_not_resurrect_deleted_information(self):
        previous = self.save("DELETED")
        current = self.save("CURRENT", decisions=[], failed_attempts=[], open_issues=[])
        self.notes(render_checkpoint_markdown(previous) + "\nCURRENT-human-note")
        prompt = self.successor_prompt()
        self.assert_excluded(prompt, previous)
        for field in ("decisions", "failed_attempts", "open_issues"):
            self.assertIn(f"{field}=[empty]", prompt)
        self.assert_checkpoint(prompt, current)

    def test_checkpoint_from_other_project_never_reaches_successor(self):
        checkpoint = self.save("OWN-PROJECT")
        other_path = self.root / "other-project"
        other_path.mkdir()
        wrong = self.save("WRONG-PROJECT", project=self.init_project(other_path))
        prompt = self.successor_prompt()
        self.assert_excluded(prompt, wrong)
        self.assert_checkpoint(prompt, checkpoint)

    def test_mcp_full_read_preserves_content_beyond_prompt_budgets(self):
        for workspace_type in (WorkspaceType.DEVELOPMENT, WorkspaceType.RESEARCH):
            with self.subTest(workspace_type=workspace_type):
                self.record = self.init_project(self.project, workspace_type=workspace_type)
                checkpoint = self.save(
                    "MCP", summary="m" * 3000 + "MCP-summary-tail", decisions=["d" * 3000 + "MCP-decision-tail"],
                )
                server = OksokoMCPServer(self.engine, bound_project_path=self.project)
                server.handle_message({"jsonrpc": "2.0", "id": 1, "method": "initialize"})
                result = server.handle_message({
                    "jsonrpc": "2.0", "id": 2, "method": "tools/call",
                    "params": {"name": "oksoko_read_memory", "arguments": {"project_path": str(self.project)}},
                })["result"]
                self.assertFalse(result["isError"], result)
                memory = json.loads(result["content"][0]["text"])
                if workspace_type == WorkspaceType.DEVELOPMENT:
                    for text in (checkpoint.checkpoint_id, checkpoint.summary, checkpoint.decisions[0],
                                 *(getattr(checkpoint, field)[0] for field in FIELDS if field != "decisions")):
                        self.assertIn(text, memory["devam_md"])
                else:
                    self.assertEqual(memory["devam_md"], "")
                    self.assertEqual(memory["checkpoint"]["checkpoint_id"], checkpoint.checkpoint_id)
                    for field in ("summary", "next_step", *FIELDS):
                        self.assertEqual(memory["checkpoint"][field], getattr(checkpoint, field))
