"""Deterministic integration tests for v0.8.8 result validation and bounded scheduled Autopilot."""

from __future__ import annotations

import io
import json
import os
import tempfile
import unittest
from contextlib import redirect_stdout
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch
from uuid import uuid4

from oksoko.adapters.fake import FakeAdapter, FakeScriptStep
from oksoko.adapters.registry import AdapterRegistry
from oksoko.cli import main as cli_main
from oksoko.config import GlobalConfig, resolve_paths
from oksoko.conversation import ConversationError, ConversationService
from oksoko.core import OksokoEngine
from oksoko.models import PermissionScope, TaskStatus
from oksoko.runner import OUTPUT_TRUNCATION_MARKER
from oksoko.verification import (
    eligible_relative_paths,
    is_denial_answer,
    is_empty_answer,
    is_exhaustive_file_inventory_request,
    is_truncated_answer,
    validate_work_result,
)
from oksoko.work import WorkService, _digest


def _create_twenty_nested_files(folder: Path) -> list[str]:
    """Create 20 eligible text files including nested paths, plus an ineligible hidden file."""
    rel_paths = [
        "README.md",
        "root_02.txt",
        "root_03.py",
        "alpha/file_04.txt",
        "alpha/file_05.py",
        "alpha/nested/file_06.md",
        "alpha/nested/file_07.json",
        "alpha/nested/deep/file_08.txt",
        "beta/file_09.py",
        "beta/file_10.txt",
        "beta/sub/file_11.md",
        "beta/sub/file_12.yaml",
        "beta/sub/deep/file_13.py",
        "gamma/file_14.txt",
        "gamma/file_15.md",
        "gamma/nested/file_16.py",
        "gamma/nested/file_17.txt",
        "delta/a/b/file_18.txt",
        "delta/a/b/file_19.py",
        "delta/a/b/file_20.md",
    ]
    for rel in rel_paths:
        target = folder / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(f"content for {rel}\n", encoding="utf-8")
    # Ineligible hidden file must be excluded from eligible paths.
    (folder / ".hidden_note.txt").write_text("hidden\n", encoding="utf-8")
    return sorted(rel_paths)


def _fake_adapter(name: str, handler, *, usage_tokens: int = 25) -> FakeAdapter:
    adapter = FakeAdapter(name, dynamic_handler=handler)
    parse_output = adapter.parse_output

    def with_usage(result):
        outcome = parse_output(result)
        return replace(outcome, raw_metadata={"usage_tokens": usage_tokens})

    adapter.parse_output = with_usage
    return adapter


class DirectResultValidationTests(unittest.TestCase):
    def setUp(self) -> None:
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.dict(os.environ, {
            "HOME": str(self.root), "PATH": os.environ.get("PATH", os.defpath),
        }, clear=True))

    def test_exhaustive_inventory_accepts_20_of_20_and_rejects_19_of_20_including_nested(self) -> None:
        project = self.root / "repo"
        project.mkdir()
        expected = _create_twenty_nested_files(project)
        self.assertEqual(len(expected), 20)
        self.assertEqual(eligible_relative_paths(project), tuple(expected))

        prompt = "List all files in this folder with their relative paths, including nested files."
        self.assertTrue(is_exhaustive_file_inventory_request(prompt))

        full_answer = "\n".join(f"- `{path}`" for path in expected)
        ok = validate_work_result(prompt, full_answer, project_dir=project, has_folder=True)
        self.assertTrue(ok.passed)
        self.assertEqual(ok.missing_paths, ())
        self.assertEqual(len(ok.expected_paths), 20)

        # Missing 1 nested file (19 of 20) must be rejected.
        missing_nested = "delta/a/b/file_20.md"
        nineteen = "\n".join(f"- `{path}`" for path in expected if path != missing_nested)
        bad = validate_work_result(prompt, nineteen, project_dir=project, has_folder=True)
        self.assertFalse(bad.passed)
        self.assertEqual(bad.category, "incomplete_inventory")
        self.assertEqual(bad.missing_paths, (missing_nested,))
        self.assertIn("19/20", bad.reason or "")

        # Mentioning only the basename of a nested file does NOT satisfy its relative path.
        basename_only = nineteen + "\n- `file_20.md`"
        bad_base = validate_work_result(prompt, basename_only, project_dir=project, has_folder=True)
        self.assertFalse(bad_base.passed)
        self.assertEqual(bad_base.missing_paths, (missing_nested,))

    def test_rejects_empty_denial_and_truncated_answers(self) -> None:
        prompt = "Summarize this project."
        for empty in ("", "   \n\t", "[]", "{}", "null", "..."):
            with self.subTest(empty=empty):
                self.assertTrue(is_empty_answer(empty))
                report = validate_work_result(prompt, empty)
                self.assertFalse(report.passed)
                self.assertEqual(report.category, "empty")

        for denial in (
            "I cannot access the files in ./project.",
            "I do not have access to your local filesystem.",
            "I'm sorry, I cannot inspect the project folder.",
            "Access denied: cannot read workspace files.",
            "Bu klasördeki dosyalara erişemiyorum.",
        ):
            with self.subTest(denial=denial):
                self.assertTrue(is_denial_answer(denial))
                report = validate_work_result(prompt, denial)
                self.assertFalse(report.passed)
                self.assertEqual(report.category, "denial")

        for truncated in (
            f"Partial result {OUTPUT_TRUNCATION_MARKER}",
            "Partial result …[truncated by Oksoko: 250 chars]",
            "Partial result [truncated]",
            "a.py\nb.py\n... and 18 more files",
            "```python\ndef unfinished():\n    pass",
        ):
            with self.subTest(truncated=truncated):
                self.assertTrue(is_truncated_answer(truncated))
                report = validate_work_result(prompt, truncated)
                self.assertFalse(report.passed)
                self.assertEqual(report.category, "truncated")

        # Exhaustive inventory with trailing ellipsis must also be rejected as truncated.
        inv_prompt = "Give an exhaustive list of all files in this directory."
        self.assertTrue(is_truncated_answer("README.md\nsrc/app.py\n...", exhaustive=True))
        inv_trunc = validate_work_result(inv_prompt, "README.md\nsrc/app.py\n...")
        self.assertFalse(inv_trunc.passed)
        self.assertEqual(inv_trunc.category, "truncated")

    def test_preserves_valid_noop_answers(self) -> None:
        cases = (
            ("Check for concrete security risks in this folder.",
             "No concrete risks found in the reviewed files."),
            ("Check if any files need formatting changes.",
             "No changes needed; all files already match the style guide."),
            ("List all files containing TODO comments.",
             "No matching files found."),
        )
        for prompt, answer in cases:
            with self.subTest(prompt=prompt):
                self.assertFalse(is_exhaustive_file_inventory_request(prompt))
                report = validate_work_result(prompt, answer)
                self.assertTrue(report.passed)
                self.assertEqual(report.category, "ok")


class WorkExecutionAndBoundedAutopilotTests(unittest.TestCase):
    def setUp(self) -> None:
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.projects = self.root / "projects"
        self.projects.mkdir()
        self.enterContext(patch.dict(os.environ, {
            "HOME": str(self.root),
            "PATH": os.environ.get("PATH", os.defpath),
            "OKSOKO_WEB_PROJECT_ROOT": str(self.projects),
        }, clear=True))
        self.paths = resolve_paths(self.root / "state")

    def make_service(self, adapters: list[FakeAdapter]) -> WorkService:
        engine = OksokoEngine(
            paths=self.paths,
            config=GlobalConfig(allowed_providers=[a.name for a in adapters], max_retries=0),
            registry=AdapterRegistry(adapters),
        )
        service = WorkService(ConversationService(engine), start=False)
        self.addCleanup(service.close)
        return service

    def _run_claimed(self, service: WorkService, job_id: str) -> dict:
        claimed = service._claim()
        self.assertIsNotNone(claimed)
        self.assertEqual(claimed["id"], job_id)
        service._run(claimed)
        return service.get(job_id)

    def _claim_bounded(self, service: WorkService, **limits) -> dict:
        run_at = datetime.now(timezone.utc) + timedelta(minutes=3)
        job = service.submit(None, {
            "text": "Summarize this text", "mode": "autopilot", "request_id": uuid4().hex,
            "run_at": run_at.isoformat(),
            "autopilot": {"max_steps": 3, "verification": "deterministic", **limits},
        })
        service.approve(job["id"], job["approval"]["digest"])
        with patch("oksoko.work._timestamp", return_value=(run_at + timedelta(seconds=1)).isoformat()):
            claimed = service._claim()
        self.assertEqual(claimed["id"], job["id"])
        return claimed

    def _assert_unknown_usage(self, job: dict, dimension: str) -> None:
        self.assertEqual(job["status"], "failed", job)
        self.assertIsNone(job["result"])
        self.assertIn(dimension, job["error"])
        self.assertEqual(job["verification"][-1]["stop_reason"], "usage_unknown")
        self.assertIs(job["verification"][-1]["passed"], False)

    def test_work_execution_validates_20_of_20_and_rejects_19_of_20_denial_truncated_and_preserves_noop(self) -> None:
        folder = self.projects / "inventory_app"
        folder.mkdir()
        expected = _create_twenty_nested_files(folder)
        mode_output = {"text": ""}

        def handler(request, _):
            stage = request.working_dir.name
            if stage == "plan":
                return FakeScriptStep(stdout=json.dumps({"steps": ["Inspect top level", "Inspect nested dirs"]}))
            if stage.startswith("verify"):
                text = mode_output["text"]
                quote = text.splitlines()[0][:40] if text.splitlines() else "answer"
                check = {"passed": True, "evidence": quote, "reason": "Verified."}
                return FakeScriptStep(stdout=json.dumps({"checks": [check] * 3}))
            return FakeScriptStep(stdout=mode_output["text"])

        service = self.make_service([_fake_adapter("one", handler), _fake_adapter("two", handler)])

        # 1. 19 of 20 rejected
        mode_output["text"] = "\n".join(expected[:-1])
        job_19 = service.submit(None, {
            "text": "List all files in this folder with relative paths.",
            "mode": "analysis", "request_id": uuid4().hex, "folder": "inventory_app",
        })
        done_19 = self._run_claimed(service, job_19["id"])
        self.assertEqual(done_19["status"], "failed")
        self.assertIn("19/20", done_19["error"])
        self.assertTrue(any(c.get("passed") is False for c in done_19["verification"]))

        # 2. 20 of 20 passes
        mode_output["text"] = "\n".join(expected)
        job_20 = service.submit(None, {
            "text": "List all files in this folder with relative paths.",
            "mode": "analysis", "request_id": uuid4().hex, "folder": "inventory_app",
        })
        done_20 = self._run_claimed(service, job_20["id"])
        self.assertEqual(done_20["status"], "succeeded")
        self.assertTrue(any("20/20" in (c.get("detail") or "") and c.get("passed") is True
                            for c in done_20["verification"]))

        # 3. Denial rejected
        mode_output["text"] = "I cannot access the files in ./project."
        job_denial = service.submit(None, {
            "text": "Summarize this folder.",
            "mode": "shadow", "request_id": uuid4().hex, "folder": "inventory_app",
        })
        done_denial = self._run_claimed(service, job_denial["id"])
        self.assertEqual(done_denial["status"], "failed")

        # 4. Truncated rejected as needs_review
        mode_output["text"] = "Partial summary [truncated]"
        job_trunc = service.submit(None, {
            "text": "Summarize this folder.",
            "mode": "shadow", "request_id": uuid4().hex, "folder": "inventory_app",
        })
        done_trunc = self._run_claimed(service, job_trunc["id"])
        self.assertEqual(done_trunc["status"], "needs_review")

        # 5. Valid no-op preserved
        mode_output["text"] = "No concrete risks found in the reviewed files."
        job_noop = service.submit(None, {
            "text": "Review this folder for concrete risks.",
            "mode": "shadow", "request_id": uuid4().hex, "folder": "inventory_app",
        })
        done_noop = self._run_claimed(service, job_noop["id"])
        self.assertEqual(done_noop["status"], "succeeded")
        self.assertEqual(done_noop["result"], "No concrete risks found in the reviewed files.")

    def test_independent_review_cannot_override_an_incorrect_folder_count(self):
        folder = self.projects / "count"
        folder.mkdir()
        _create_twenty_nested_files(folder)
        stages = []

        def answer(request, _):
            stages.append(request.working_dir.name)
            return FakeScriptStep(stdout="19 files")

        service = self.make_service([_fake_adapter(name, answer) for name in ("one", "two", "three")])
        run_at = datetime.now(timezone.utc) + timedelta(minutes=3)
        for mode in ("tournament", "autopilot"):
            with self.subTest(mode=mode):
                stages.clear()
                options = {} if mode == "tournament" else {
                    "run_at": run_at.isoformat(),
                    "autopilot": {"max_steps": 1, "max_repairs": 0, "verification": "independent_agent"},
                }
                job = service.submit(None, {
                    "text": "How many files are in this folder?", "folder": "count",
                    "mode": mode, "request_id": uuid4().hex, **options,
                })
                if mode == "autopilot":
                    service.approve(job["id"], job["approval"]["digest"])
                with patch("oksoko.work._timestamp", return_value=(run_at + timedelta(seconds=1)).isoformat()):
                    done = self._run_claimed(service, job["id"])
                self.assertEqual(done["status"], "failed")
                self.assertIn("20 eligible files", done["error"])
                self.assertEqual(stages, ["candidate-a" if mode == "tournament" else "autopilot-step-1"])

    def test_legacy_autopilot_schedule_and_approval_preserved(self) -> None:
        adapter = _fake_adapter("one", lambda req, _: FakeScriptStep(stdout="Concise grounded summary."))
        service = self.make_service([adapter])
        run_at = datetime.now(timezone.utc) + timedelta(minutes=5)
        job = service.submit(None, {
            "text": "Kısa özet yap",
            "mode": "autopilot",
            "request_id": "legacy-req-1",
            "run_at": run_at.isoformat(),
        })
        self.assertEqual(job["status"], "awaiting_approval")
        self.assertNotIn("autopilot", job)
        self.assertEqual(set(job["approval"].keys()), {"digest", "scope", "runs"})
        self.assertEqual(job["approval"]["scope"], "read_only")
        self.assertEqual(job["approval"]["runs"], 1)
        expected_legacy_digest = _digest([
            "schedule", job["id"], job["request_digest"] if "request_digest" in job else _digest([
                "autopilot", "Kısa özet yap",
                run_at.astimezone(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z"), None,
            ]),
            "chat_only", False, 1,
        ])
        self.assertEqual(job["approval"]["digest"], expected_legacy_digest)

        scheduled = service.approve(job["id"], expected_legacy_digest)
        self.assertEqual(scheduled["status"], "scheduled")
        with patch("oksoko.work._timestamp", return_value=(run_at + timedelta(seconds=1)).isoformat()):
            done = self._run_claimed(service, job["id"])
        self.assertEqual(done["status"], "succeeded")
        self.assertIsNone(service._claim())

        # Read-only service against a legacy DB without autopilot_config column still works.
        with service.conversations._database() as db:
            db.execute("ALTER TABLE panel_work DROP COLUMN autopilot_config")
        ro_service = WorkService(ConversationService(service.engine, read_only=True), start=False)
        self.addCleanup(ro_service.close)
        loaded = ro_service.get(job["id"])
        self.assertEqual(loaded["status"], "succeeded")

    def test_bounded_autopilot_rejects_command_execution_and_prevents_duplicate_triggers(self) -> None:
        adapter = _fake_adapter("one", lambda req, _: FakeScriptStep(stdout="Grounded result."))
        service = self.make_service([adapter])
        run_at = (datetime.now(timezone.utc) + timedelta(minutes=5)).isoformat()

        # Command execution or write scope keys under chat/read-only must be rejected.
        for bad_cfg in (
            {"max_steps": 2, "commands": [["echo", "hi"]]},
            {"max_steps": 2, "permission_scope": "workspace_write"},
            {"max_steps": 2, "argv": ["ls"]},
            {"max_steps": 0},
            {"max_repairs": 99},
            {"verification": "shell"},
        ):
            with self.subTest(bad_cfg=bad_cfg), self.assertRaises(ConversationError) as err:
                service.submit(None, {
                    "text": "Run check", "mode": "autopilot", "request_id": uuid4().hex,
                    "run_at": run_at, "autopilot": bad_cfg,
                })
            self.assertEqual(err.exception.status, 400)

        # Autopilot config on non-autopilot mode rejected.
        with self.assertRaises(ConversationError) as err:
            service.submit(None, {
                "text": "Run check", "mode": "analysis", "request_id": uuid4().hex,
                "autopilot": {"max_steps": 2},
            })
        self.assertEqual(err.exception.status, 400)

        # Approval binds autopilot limits and prevents duplicate triggers.
        job = service.submit(None, {
            "text": "Run bounded check", "mode": "autopilot", "request_id": "bounded-once",
            "run_at": run_at,
            "autopilot": {"max_steps": 2, "max_duration_seconds": 60, "max_tokens": 500, "max_repairs": 1,
                          "verification": "deterministic"},
        })
        self.assertEqual(job["status"], "awaiting_approval")
        self.assertEqual(job["approval"]["autopilot"]["max_steps"], 2)
        self.assertIsNone(service._claim())

        # Wrong digest refused; valid digest works once; replay refused.
        with self.assertRaises(ConversationError):
            service.approve(job["id"], "0" * 64)
        approved = service.approve(job["id"], job["approval"]["digest"])
        self.assertEqual(approved["status"], "scheduled")
        with self.assertRaises(ConversationError):
            service.approve(job["id"], job["approval"]["digest"])

        # Cannot claim before run_at; claims exactly once at/after run_at.
        self.assertIsNone(service._claim())
        after = (datetime.fromisoformat(run_at) + timedelta(seconds=2)).isoformat()
        with patch("oksoko.work._timestamp", return_value=after):
            done = self._run_claimed(service, job["id"])
            self.assertEqual(done["status"], "succeeded")
            self.assertIsNone(service._claim())
        self.assertEqual(len(adapter.calls), 1)

    def test_bounded_autopilot_multistep_verified_repair_succeeds_without_commands(self) -> None:
        folder = self.projects / "bounded_repo"
        folder.mkdir()
        expected = _create_twenty_nested_files(folder)
        scopes_seen: list[PermissionScope] = []

        def handler(request, _):
            scopes_seen.append(request.permission_scope)
            stage = request.working_dir.name
            if stage == "autopilot-step-1":
                return FakeScriptStep(stdout=json.dumps({"done": False, "output": "Scanned root and alpha."}))
            if stage == "autopilot-step-2":
                # Deliberately miss 1 of 20 nested files to trigger bounded repair.
                return FakeScriptStep(stdout=json.dumps({"done": True, "output": "\n".join(expected[:-1])}))
            if stage == "autopilot-repair-1":
                # Repair returns all 20 of 20 eligible relative paths.
                return FakeScriptStep(stdout="\n".join(expected))
            if stage.startswith("autopilot-verify"):
                check = {"passed": True, "evidence": expected[0], "reason": "All 20 paths verified."}
                return FakeScriptStep(stdout=json.dumps({"checks": [check] * 3}))
            return FakeScriptStep(stdout="unexpected")

        one = _fake_adapter("one", handler)
        two = _fake_adapter("two", handler)
        service = self.make_service([one, two])
        run_at = datetime.now(timezone.utc) + timedelta(minutes=3)
        job = service.submit(None, {
            "text": "List all files in this folder with their relative paths including nested files.",
            "mode": "autopilot",
            "request_id": "bounded-repair-ok",
            "run_at": run_at.isoformat(),
            "folder": "bounded_repo",
            "autopilot": {
                "max_steps": 3, "max_duration_seconds": 120, "max_tokens": 500,
                "max_repairs": 1, "verification": "both",
            },
        })
        service.approve(job["id"], job["approval"]["digest"])
        with patch("oksoko.work._timestamp", return_value=(run_at + timedelta(seconds=1)).isoformat()):
            done = self._run_claimed(service, job["id"])

        self.assertEqual(done["status"], "succeeded")
        self.assertEqual(done["result"], "\n".join(expected))
        self.assertEqual(service.work_usage(job["id"])["tokens"], 100)
        self.assertTrue(all(scope == PermissionScope.CHAT_ONLY for scope in scopes_seen))
        self.assertTrue(any(c.get("stop_reason") == "completed" for c in done["verification"]))
        self.assertTrue(any("20/20" in (c.get("detail") or "") for c in done["verification"]))

    def test_unknown_tokens_stop_before_another_step_or_success(self) -> None:
        for done in (False, True):
            with self.subTest(done=done):
                reply = json.dumps({"done": done, "output": "Grounded answer."})
                agent = FakeAdapter("one", script=[FakeScriptStep(stdout=reply)])
                service = self.make_service([agent])
                job = self._claim_bounded(service, max_tokens=100)
                service._run(job)
                self.assertEqual(len(agent.calls), 1)
                result = service.get(job["id"])
                self.assertIsNone(result["metrics"][0]["tokens"])
                self._assert_unknown_usage(result, "tokens")

    def test_measured_first_step_cannot_hide_missing_final_usage(self) -> None:
        agent = FakeAdapter("one", script=[
            FakeScriptStep(stdout='{"done":false,"output":"In progress."}'),
            FakeScriptStep(stdout="Grounded answer."),
        ])
        parse = agent.parse_output

        def report_first_only(process):
            result = parse(process)
            return replace(result, raw_metadata={"usage_tokens": 25}) if len(agent.calls) == 1 else result

        agent.parse_output = report_first_only
        service = self.make_service([agent])
        job = self._claim_bounded(service, max_tokens=100)
        service._run(job)
        result = service.get(job["id"])
        self.assertEqual(len(agent.calls), 2)
        self.assertEqual({m["stage"]: m["tokens"] for m in result["metrics"]},
                         {"autopilot-step-1": 25, "autopilot-step-2": None})
        self._assert_unknown_usage(result, "tokens")

    def test_quota_observations_never_supply_task_usage(self) -> None:
        for delta in (None, 0.0, 1.5):
            with self.subTest(account_delta=delta):
                agent = _fake_adapter("one", lambda *_: FakeScriptStep(stdout="Grounded answer."))
                service = self.make_service([agent])
                job = self._claim_bounded(service, max_tokens=100, max_quota_points=10)
                with patch("oksoko.work_execution._observation_delta", return_value=delta):
                    service._run(job)
                self.assertEqual(len(agent.calls), 1)
                result = service.get(job["id"])
                self.assertEqual(result["metrics"][0]["quota_points"], delta)
                self.assertEqual(service.work_usage(job["id"]), {"tokens": 25, "quota_points": None})
                self._assert_unknown_usage(result, "quota_points")

    def test_zero_tokens_and_disabled_budgets_allow_completion(self) -> None:
        def answer(_, call):
            return FakeScriptStep(stdout=json.dumps({"done": call == 2, "output": "Grounded answer."}))

        for measured in (True, False):
            with self.subTest(measured=measured):
                agent = (_fake_adapter("one", answer, usage_tokens=0) if measured
                         else FakeAdapter("one", dynamic_handler=answer))
                service = self.make_service([agent])
                job = self._claim_bounded(service, max_tokens=1 if measured else None)
                self.assertEqual(service.work_usage(job["id"]), {"tokens": 0, "quota_points": 0.0})
                service._run(job)
                self.assertEqual(len(agent.calls), 2)
                self.assertEqual(service.get(job["id"])["status"], "succeeded")
                self.assertEqual(service.work_usage(job["id"])["tokens"], 0 if measured else None)

    def test_unknown_launched_attempt_blocks_in_stage_failover(self) -> None:
        def answer(request, _):
            if request.attempt_number == 1:
                return FakeScriptStep(returncode=1, stderr="Rate limit exceeded")
            return FakeScriptStep(stdout="Unexpected retry.")

        agents = [FakeAdapter(name, dynamic_handler=answer) for name in ("one", "two")]
        service = self.make_service(agents)
        service.engine.config.max_retries = 1
        job = self._claim_bounded(service, max_tokens=100)
        service._run(job)
        self.assertEqual(sum(len(agent.calls) for agent in agents), 1)
        self._assert_unknown_usage(service.get(job["id"]), "tokens")

    def test_recovery_detects_missing_metrics_even_after_restoring_a_successful_stage(self) -> None:
        for cap in (100, None):
            with self.subTest(max_tokens=cap):
                agent = _fake_adapter("one", lambda *_: FakeScriptStep(stdout="Grounded answer."))
                service = self.make_service([agent])
                job = self._claim_bounded(service, max_tokens=cap)
                with (patch.object(service, "record_metrics", side_effect=KeyboardInterrupt),
                      self.assertRaises(KeyboardInterrupt)):
                    service._run(job)
                self.assertIsNone(service.completed_stage(job["id"], "autopilot-step-1"))
                self.assertFalse(service._recover())
                saved = service.completed_stage(job["id"], "autopilot-step-1")
                self.assertEqual(service.engine.store.get_task(saved["task_id"]).status, TaskStatus.SUCCEEDED)
                self.assertEqual(service.get(job["id"])["metrics"], [])
                result = self._run_claimed(service, job["id"])
                self.assertEqual(len(agent.calls), 1)
                if cap is None:
                    self.assertEqual(result["status"], "succeeded")
                    self.assertEqual(result["result"], "Grounded answer.")
                else:
                    self._assert_unknown_usage(result, "tokens")

    def test_recovery_checks_earlier_dispatches_despite_a_measured_latest_stage(self) -> None:
        agent = _fake_adapter("one", lambda *_: FakeScriptStep(stdout='{"done":false,"output":"In progress."}'))
        service = self.make_service([agent])
        job = self._claim_bounded(service, max_tokens=100)
        record = service.record_metrics

        def interrupt_after_second_stage(entries):
            record(entries)
            if entries[0]["stage"] == "autopilot-step-2":
                raise KeyboardInterrupt

        with (patch.object(service, "record_metrics", side_effect=interrupt_after_second_stage),
              self.assertRaises(KeyboardInterrupt)):
            service._run(job)
        self.assertFalse(service._recover())
        with service.conversations._database() as db:
            db.execute("DELETE FROM panel_work_metrics WHERE work_id = ? AND stage = 'autopilot-step-1'", (job["id"],))
        result = self._run_claimed(service, job["id"])
        self.assertEqual([(m["stage"], m["tokens"]) for m in result["metrics"]], [("autopilot-step-2", 25)])
        self.assertEqual(len(agent.calls), 2)
        self._assert_unknown_usage(result, "tokens")

    def test_required_review_and_final_turn_budget_cannot_be_skipped(self):
        run_at = datetime.now(timezone.utc) + timedelta(minutes=3)
        for verification, cap, reason in (("both", 100, "verification_unavailable"),
                                          ("deterministic", 10, "cost_limit_reached")):
            with self.subTest(verification=verification):
                agent = _fake_adapter("one", lambda *_: FakeScriptStep(stdout="Complete answer"), usage_tokens=60)
                service = self.make_service([agent])
                job = service.submit(None, {
                    "text": "Summarize this text", "mode": "autopilot", "request_id": "end-" + verification,
                    "run_at": run_at.isoformat(), "autopilot": {
                        "max_steps": 2, "max_tokens": cap, "verification": verification, "max_repairs": 1,
                    },
                })
                service.approve(job["id"], job["approval"]["digest"])
                with patch("oksoko.work._timestamp", return_value=(run_at + timedelta(seconds=1)).isoformat()):
                    done = self._run_claimed(service, job["id"])
                self.assertEqual(done["status"], "failed")
                self.assertEqual(len(agent.calls), 1)
                self.assertIn(reason, [check.get("stop_reason") for check in done["verification"]])

    def test_bounded_autopilot_explicit_stops_on_step_repair_cost_and_time_limits(self) -> None:
        folder = self.projects / "limits_repo"
        folder.mkdir()
        expected = _create_twenty_nested_files(folder)
        run_at = datetime.now(timezone.utc) + timedelta(minutes=3)
        after = (run_at + timedelta(seconds=1)).isoformat()

        # 1. Step limit reached
        never_done = _fake_adapter(
            "one",
            lambda req, _: FakeScriptStep(stdout=json.dumps({"done": False, "output": "Still working"})),
        )
        service = self.make_service([never_done])
        job_step = service.submit(None, {
            "text": "Analyze project", "mode": "autopilot", "request_id": "stop-step",
            "run_at": run_at.isoformat(),
            "autopilot": {"max_steps": 2, "max_duration_seconds": 120, "max_repairs": 0,
                          "verification": "deterministic"},
        })
        service.approve(job_step["id"], job_step["approval"]["digest"])
        with patch("oksoko.work._timestamp", return_value=after):
            done_step = self._run_claimed(service, job_step["id"])
        self.assertEqual(done_step["status"], "failed")
        self.assertEqual(len(never_done.calls), 2)
        self.assertTrue(any(c.get("stop_reason") == "step_limit_reached" for c in done_step["verification"]))

        # 2. Repair limit reached (keeps returning 19 of 20)
        always_19 = _fake_adapter("one", lambda req, _: FakeScriptStep(stdout="\n".join(expected[:-1])))
        service2 = self.make_service([always_19])
        job_rep = service2.submit(None, {
            "text": "List all files in this folder.", "mode": "autopilot", "request_id": "stop-repair",
            "run_at": run_at.isoformat(), "folder": "limits_repo",
            "autopilot": {"max_steps": 2, "max_duration_seconds": 120, "max_repairs": 1,
                          "verification": "deterministic"},
        })
        service2.approve(job_rep["id"], job_rep["approval"]["digest"])
        with patch("oksoko.work._timestamp", return_value=after):
            done_rep = self._run_claimed(service2, job_rep["id"])
        self.assertEqual(done_rep["status"], "failed")
        self.assertEqual(len(always_19.calls), 2)  # 1 step + 1 bounded repair
        self.assertTrue(any(c.get("stop_reason") == "repair_limit_reached" for c in done_rep["verification"]))

        # 3. Cost limit (tokens) reached before step 2
        pricey = _fake_adapter(
            "one",
            lambda req, _: FakeScriptStep(stdout=json.dumps({"done": False, "output": "Step 1"})),
            usage_tokens=60,
        )
        service3 = self.make_service([pricey])
        job_cost = service3.submit(None, {
            "text": "Analyze project", "mode": "autopilot", "request_id": "stop-cost",
            "run_at": run_at.isoformat(),
            "autopilot": {"max_steps": 3, "max_duration_seconds": 120, "max_tokens": 50, "max_repairs": 0,
                          "verification": "deterministic"},
        })
        service3.approve(job_cost["id"], job_cost["approval"]["digest"])
        with patch("oksoko.work._timestamp", return_value=after):
            done_cost = self._run_claimed(service3, job_cost["id"])
        self.assertEqual(done_cost["status"], "failed")
        self.assertEqual(len(pricey.calls), 1)
        self.assertTrue(any(c.get("stop_reason") == "cost_limit_reached" for c in done_cost["verification"]))

        # 4. Time limit reached before step 2
        slow = _fake_adapter(
            "one",
            lambda req, _: FakeScriptStep(stdout=json.dumps({"done": False, "output": "Step 1"})),
        )
        service4 = self.make_service([slow])
        job_time = service4.submit(None, {
            "text": "Analyze project", "mode": "autopilot", "request_id": "stop-time",
            "run_at": run_at.isoformat(),
            "autopilot": {"max_steps": 3, "max_duration_seconds": 10, "max_repairs": 0,
                          "verification": "deterministic"},
        })
        service4.approve(job_time["id"], job_time["approval"]["digest"])
        ticks = iter([100.0, 100.5, 115.0, 115.5, 120.0])
        with (patch("oksoko.work._timestamp", return_value=after),
              patch("oksoko.work_execution.time.monotonic", side_effect=lambda: next(ticks, 125.0))):
            done_time = self._run_claimed(service4, job_time["id"])
        self.assertEqual(done_time["status"], "failed")
        self.assertEqual(len(slow.calls), 1)
        self.assertTrue(any(c.get("stop_reason") == "time_limit_reached" for c in done_time["verification"]))

    def test_bounded_autopilot_does_not_retry_uncertain_needs_review_stage(self) -> None:
        truncated = _fake_adapter(
            "one",
            lambda req, _: FakeScriptStep(stdout=f"Cut off {OUTPUT_TRUNCATION_MARKER}"),
        )
        service = self.make_service([truncated])
        run_at = datetime.now(timezone.utc) + timedelta(minutes=3)
        job = service.submit(None, {
            "text": "Analyze project", "mode": "autopilot", "request_id": "no-uncertain-retry",
            "run_at": run_at.isoformat(),
            "autopilot": {"max_steps": 3, "max_duration_seconds": 120, "max_repairs": 2,
                          "verification": "deterministic"},
        })
        service.approve(job["id"], job["approval"]["digest"])
        with patch("oksoko.work._timestamp", return_value=(run_at + timedelta(seconds=1)).isoformat()):
            done = self._run_claimed(service, job["id"])
        self.assertEqual(done["status"], "needs_review")
        self.assertEqual(len(truncated.calls), 1)

    def test_cli_work_submit_supports_bounded_autopilot_flags(self) -> None:
        run_at = (datetime.now(timezone.utc) + timedelta(minutes=10)).isoformat()
        buf = io.StringIO()
        with redirect_stdout(buf):
            code = cli_main([
                "--json",
                "work", "submit",
                "--mode", "autopilot",
                "--run-at", run_at,
                "--max-steps", "2",
                "--max-duration", "90",
                "--max-tokens", "400",
                "--max-repairs", "1",
                "--verification", "deterministic",
                "Bounded CLI autopilot check",
            ])
        self.assertEqual(code, 0)
        payload = json.loads(buf.getvalue())
        self.assertEqual(payload["status"], "awaiting_approval")
        self.assertEqual(payload["autopilot"]["max_steps"], 2)
        self.assertEqual(payload["autopilot"]["max_duration_seconds"], 90.0)
        self.assertEqual(payload["autopilot"]["max_tokens"], 400)
        self.assertEqual(payload["autopilot"]["max_repairs"], 1)
        self.assertEqual(payload["autopilot"]["verification"], "deterministic")
        self.assertEqual(payload["approval"]["autopilot"], payload["autopilot"])


if __name__ == "__main__":
    unittest.main()
