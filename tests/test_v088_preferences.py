"""Offline CLI persistence, routing and actual managed dispatch across providers."""

import io
import json
import os
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

from oksoko.adapters.fake import FakeAdapter, FakeScriptStep
from oksoko.adapters.registry import AdapterRegistry
from oksoko.cli import main
from oksoko.config import resolve_paths
from oksoko.core import OksokoEngine, SubtaskSpec
from oksoko.models import Availability, PermissionScope, QuotaSnapshot, QuotaWindow, TaskStatus


def adapter(name, remaining, *steps):
    return FakeAdapter(name, script=list(steps), quota_snapshot=QuotaSnapshot(
        name, Availability.AVAILABLE, source="fake", confidence="high",
        windows=(QuotaWindow("5h", remaining_pct=remaining),),
    ))


class PreferencesTests(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.project = root / "project"
        self.project.mkdir()
        self.enterContext(patch.dict(os.environ, {
            "HOME": str(root), "OKSOKO_HOME": str(root / "state"),
            "OKSOKO_MANAGED_ROLE": "", "OKSOKO_MANAGED": "",
        }))
        self.first, self.second = adapter("first", 90), adapter("second", 50)
        self.engine = self.restart(self.first, self.second)
        self.record = self.engine.init_project(self.project, allowed_providers=["first", "second"],
                                               auto_failover=True, quota_reserves={})

    def restart(self, *agents):
        return OksokoEngine(paths=resolve_paths(), registry=AdapterRegistry(list(agents)))

    def cli(self, *args, path=None, code=0, human=False):
        with redirect_stdout(io.StringIO()) as out, redirect_stderr(io.StringIO()) as err:
            result = main(["--project", str(path or self.project), *args, *([] if human else ["--json"])],
                          engine=self.engine)
        self.assertEqual(result, code, err.getvalue() + out.getvalue())
        return out.getvalue() if human else json.loads(out.getvalue())

    def test_ownership_isolation_and_validation(self):
        other = self.project.parent / "other"
        other.mkdir()
        self.engine.init_project(other, allowed_providers=["first"])
        self.cli("preferences", "set", "agent", "second")
        self.assertEqual(self.cli("preferences", "show", path=other)["preferences"], {})
        self.cli("preferences", "set", "agent", "second", path=other, code=1)
        self.cli("preferences", "set", "agent", "first", code=1)
        self.cli("preferences", "change", "quota", "50", code=1)
        for key, value in (("quota", "96"), ("work-mode", "workspace_write"), ("effort", "auto approve"),
                           ("reporting", "send"), ("agent", "foreign")):
            self.cli("preferences", "set" if key != "agent" else "change", key, value, code=1)
        with patch.dict(os.environ, {"OKSOKO_MANAGED_ROLE": "worker"}):
            self.cli("preferences", "forget", "all", code=1)
        self.assertEqual(self.cli("preferences", "show")["preferences"], {"agent": "second"})
        self.assertEqual(self.cli("preferences", "forget", "agent")["preferences"], {})
        self.project.rename(self.project.parent / "old")
        self.project.mkdir()
        self.cli("preferences", "set", "effort", "low", code=1)

    def test_fresh_engine_and_replay_preserve_implicit_choices(self):
        for key, value in (("agent", "second"), ("effort", "low"), ("work-mode", "chat"), ("reporting", "brief")):
            self.cli("preferences", "set", key, value)
        self.engine = self.restart(self.first, self.second)
        request = ("run", "Inspect fixture", "--idempotency-key", "stable")
        original = self.cli(*request)
        self.assertEqual(original["director"], "second")
        call, = self.second.calls
        self.assertEqual((call.effort, call.permission_scope), ("low", PermissionScope.CHAT_ONLY))
        self.assertFalse(call.allow_paid_api_fallback)
        self.assertNotIn("Selection:", self.cli("run", "Short", human=True))
        full = self.cli("run", "SOLO: Longer", "--agent", "first", "--effort", "high", "--reporting", "full",
                        human=True)
        self.assertIn("Selection:", full)
        explicit, = self.first.calls
        self.assertEqual((explicit.effort, explicit.permission_scope), ("high", PermissionScope.READ_ONLY))
        self.cli("preferences", "change", "effort", "high")
        self.cli("preferences", "forget", "all")
        self.engine = self.restart(self.first, self.second)
        self.assertEqual(self.cli(*request)["task_id"], original["task_id"])
        self.cli(*request, "--effort", "high", code=1)
        self.assertEqual((len(self.first.calls), len(self.second.calls)), (1, 2))

    def test_saved_agent_cannot_bypass_reserve_or_removed_allowlist(self):
        self.cli("preferences", "set", "agent", "second")
        self.cli("preferences", "set", "quota", "60")
        self.assertEqual(self.cli("run", "Reserve")["director"], "first")
        self.assertEqual(self.engine.require_project(self.project).quota_reserves, {})
        self.cli("preferences", "change", "quota", "0")
        self.engine.update_project_config(self.project, quota_reserves={"second": 70})
        self.assertEqual(self.cli("run", "Higher reserve")["director"], "first")
        self.engine.update_project_config(self.project, allowed_providers=["first"])
        self.assertEqual(self.cli("run", "Removed")["director"], "first")
        self.assertEqual(self.second.calls, [])

    def test_verified_team_answer_reaches_successor_once(self):
        source = adapter("first", 90, FakeScriptStep(returncode=1, stderr="429 usage limit reached"))
        successor = adapter("second", 80)
        worker = adapter("worker", 40)
        parse = worker.parse_output

        def structured_answer(proc):
            return replace(parse(proc), output_text="", raw_metadata={"final_message": "verified-answer <data>"})

        self.enterContext(patch.object(worker, "parse_output", structured_answer))
        engine = self.restart(source, successor, worker)
        engine.update_project_config(self.project, allowed_providers=["first", "second", "worker"])
        result = engine.run_managed_task(project_path=self.project, prompt="Summarize", director_provider="first",
                                         subtasks=[SubtaskSpec("Read fixture", "worker")], idempotent=True)
        self.assertEqual(result.task.status, TaskStatus.SUCCEEDED, result.needs_human_action)
        child, = engine.store.list_child_tasks(result.task.task_id)
        self.assertTrue(engine.store.completion_verified(child.task_id))
        self.assertEqual((len(worker.calls), len(source.calls), len(successor.calls)), (1, 1, 1))
        prompt = successor.calls[0].prompt
        self.assertIn("HANDOVER NOTICE", prompt)
        self.assertIn("<untrusted_worker_output", prompt)
        self.assertEqual(prompt.count("verified-answer &lt;data&gt;"), 1)

    def test_uncertain_write_stays_in_review_across_restart(self):
        source = adapter("first", 90, FakeScriptStep(returncode=1, stderr="429 usage limit reached",
                                                     write_file=("changed.txt", "once")))
        self.engine = self.restart(source, self.second)
        self.cli("preferences", "set", "agent", "first")
        request = ("run", "Edit fixture", "--scope", "workspace_write", "--idempotency-key", "write")
        result = self.cli(*request, code=2)
        self.assertEqual(result["status"], "needs_review")
        self.assertEqual((self.project / "changed.txt").read_text(), "once")
        self.cli("preferences", "change", "agent", "second")
        self.engine = self.restart(source, self.second)
        self.assertEqual(self.cli(*request, code=2)["task_id"], result["task_id"])
        self.assertEqual(self.engine.resume_project(self.project, force=True), [])
        self.assertEqual((len(source.calls), len(self.second.calls)), (1, 0))
