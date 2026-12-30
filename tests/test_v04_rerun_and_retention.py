"""Offline CLI and engine coverage for task re-runs and journal retention."""

import hashlib
import io
import json
import os
import stat
import subprocess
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
from oksoko.core import OksokoEngine, PolicyViolationError, SubtaskSpec
from oksoko.models import PermissionScope, TaskStatus
from oksoko.store import StateStore, StoreError


class RerunAndRetentionTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.project = self.root / "project"
        self.project.mkdir()
        self.home = self.root / "home"
        self.enterContext(patch.dict(os.environ, {"OKSOKO_HOME": str(self.home), "OKSOKO_MANAGED_ROLE": ""}))
        self.original = FakeAdapter("original")
        self.alternative = FakeAdapter("alternative")
        self.registry = AdapterRegistry([self.original, self.alternative])
        self.engine = OksokoEngine(paths=resolve_paths(self.home), registry=self.registry)
        self.store = self.engine.store
        self.project_id = self.engine.init_project(
            self.project, allowed_providers=["original", "alternative"],
        ).project_id

    def run_original(self, **overrides):
        return self.engine.run_managed_task(**{
            "project_path": self.project, "prompt": "SOLO: Inspect the fixture",
            "director_provider": "original", "idempotent": True, **overrides,
        })

    def cli(self, *args, use_engine=True, expected=0):
        with redirect_stdout(io.StringIO()) as stdout, redirect_stderr(io.StringIO()) as stderr:
            code = main(["--project", str(self.project), *args], engine=self.engine if use_engine else None)
        self.assertEqual(code, expected, stderr.getvalue())
        return json.loads(stdout.getvalue()) if code == 0 else stderr.getvalue()

    def test_rerun_dry_run_never_writes_or_launches(self):
        original = self.run_original()
        with patch.object(StateStore, "transaction", side_effect=AssertionError("unexpected write")), \
                patch.object(self.registry, "safe_probe_quota", side_effect=AssertionError("unexpected probe")):
            plan = self.cli("rerun", original.task.task_id)
            self.assertTrue(self.cli("rerun", original.task.task_id, use_engine=False)["dry_run"])
        self.assertTrue(plan["dry_run"])
        self.assertEqual(set(plan["candidate_providers"]), {"original", "alternative"})
        self.assertEqual(plan["effective_scope"], "read_only")
        self.assertEqual(plan["replay_risks"], [])
        self.assertEqual(len(self.original.calls), 1)
        self.assertEqual(len(self.alternative.calls), 0)

    def test_confirmed_rerun_creates_new_task_from_selected_checkpoint(self):
        original = self.run_original(model="fixture-model", timeout_seconds=42)
        subsequent = self.run_original(prompt="A more recent task")
        original_events = self.store.list_events(task_id=original.task.task_id)
        result = self.cli("rerun", original.task.task_id, "--from-checkpoint", original.checkpoint_id, "--confirm")
        new = self.store.get_task(result["task_id"])
        self.assertEqual(new.status, TaskStatus.SUCCEEDED)
        self.assertNotEqual(new.task_id, original.task.task_id)
        self.assertNotEqual(new.idempotency_key, original.task.idempotency_key)
        self.assertEqual(new.execution_spec, original.task.execution_spec)
        self.assertEqual(new.timeout_seconds, 42)
        self.assertEqual(self.store.get_task(original.task.task_id), original.task)
        self.assertEqual(self.store.list_events(task_id=original.task.task_id), original_events)
        [link] = self.store.list_events(task_id=new.task_id, event_type="task.rerun_of")
        self.assertEqual(link["payload"], {
            "original_task_id": original.task.task_id, "checkpoint_id": original.checkpoint_id,
        })
        request = self.registry.get(new.assigned_provider).calls[-1]
        self.assertIn(original.checkpoint_id, request.prompt)
        self.assertNotIn(subsequent.checkpoint_id, request.prompt)
        with self.assertRaisesRegex(StoreError, "Published checkpoint not found"):
            self.engine.rerun_task(
                original.task.task_id, project_path=self.project, from_checkpoint=subsequent.checkpoint_id,
            )

    def test_rerun_requires_all_matching_risk_acknowledgements(self):
        original = self.run_original(has_external_side_effects=True, idempotent=False).task
        with patch.object(self.store, "transaction", side_effect=AssertionError("unexpected write")):
            plan = self.cli("rerun", original.task_id, "--ack-replay-risk", "has_external_side_effects")
            self.assertEqual(set(plan["replay_risks"]), {"has_external_side_effects", "non_idempotent"})
            error = self.cli("rerun", original.task_id, "--confirm", expected=1)
            self.assertIn("--ack-replay-risk has_external_side_effects", error)
            error = self.cli("rerun", original.task_id, "--confirm", "--ack-replay-risk", "non_idempotent", expected=1)
            self.assertIn("--ack-replay-risk has_external_side_effects", error)
        self.cli("rerun", original.task_id, "--confirm", "--ack-replay-risk", "non_idempotent",
                 "--ack-replay-risk", "has_external_side_effects")

    def test_prompt_loss_and_an_uncertain_launch_are_flagged(self):
        original = self.run_original(prompt="token=original-private-value").task
        with self.store.transaction() as conn:
            conn.execute("UPDATE attempts SET launch_acknowledged = 0 WHERE task_id = ?", (original.task_id,))
        plan = self.cli("rerun", original.task_id)
        self.assertEqual(set(plan["replay_risks"]), {"prompt_blocked", "uncertain_launch"})
        error = self.cli("rerun", original.task_id, "--confirm", "--ack-replay-risk", "prompt_blocked", expected=1)
        self.assertIn("--ack-replay-risk uncertain_launch", error)
        error = self.cli("rerun", original.task_id, "--confirm", "--ack-replay-risk", "prompt_blocked",
                         "--ack-replay-risk", "uncertain_launch", expected=1)
        self.assertIn("Stored prompt cannot be verified", error)

    def test_rerun_uses_current_project_allowlist(self):
        original = self.run_original().task
        self.engine.update_project_config(self.project, allowed_providers=["alternative"])
        plan = self.cli("rerun", original.task_id)
        self.assertEqual(plan["candidate_providers"], ["alternative"])
        self.assertEqual(plan["selected_provider"], "alternative")
        result = self.cli("rerun", original.task_id, "--confirm")
        self.assertEqual(result["director"], "alternative")
        self.assertEqual(len(self.original.calls), 1)

    def test_write_rerun_captures_new_digest_bound_deliverable(self):
        def git(*args):
            subprocess.run(["git", *args], cwd=self.project, check=True, capture_output=True)

        git("init", "-b", "main")
        git("-c", "user.name=Fixture", "-c", "user.email=fixture@example.test",
            "commit", "--allow-empty", "-m", "Initial")
        self.original.enqueue(FakeScriptStep(write_file=("first.txt", "original edit")))
        original = self.run_original(permission_scope=PermissionScope.WORKSPACE_WRITE).task
        for adapter in (self.original, self.alternative):
            adapter.enqueue(FakeScriptStep(stdout="Tests passed.", write_file=("artifact.txt", "replayed artifact")))
        parse = self.original.parse_output
        def with_check(process):
            return replace(parse(process), raw_metadata={"check_commands": [{"kind": "test", "exit_code": 0}]})

        with patch.object(self.original, "parse_output", side_effect=with_check), \
                patch.object(self.alternative, "parse_output", side_effect=with_check):
            rerun = self.engine.rerun_task(original.task_id, project_path=self.project, confirm=True)
        self.assertEqual(rerun.task.status, TaskStatus.SUCCEEDED)
        self.assertFalse((self.project / "artifact.txt").exists())
        delivery = self.engine.inspect_deliverable(self.project, rerun.task.task_id)
        expected_digest = hashlib.sha256((Path(delivery["deliverable_dir"]) / "manifest.json").read_bytes()).hexdigest()
        self.assertEqual(delivery["manifest_sha256"], expected_digest)
        claim, = delivery["proof"]["claims"]
        self.assertEqual(claim["status"], "unverified")
        ref, = claim["evidence"]
        self.assertEqual(ref["task_id"], rerun.task.task_id)
        self.assertEqual(ref["attempt_id"], self.store.list_attempts(rerun.task.task_id)[-1]["attempt_id"])
        self.assertNotIn("manifest_sha256", ref)
        self.assertEqual(ref["source"], "attempt")
        self.assertEqual(delivery["proof"]["check_outcomes"]["test"], "unknown")
        self.assertEqual(delivery["proof"]["fixed_test_outcome"], "unknown")
        transitions = self.store.list_events(task_id=rerun.task.task_id, event_type="task.transitioned")
        self.assertEqual(transitions[0]["payload"]["manifest_sha256"], expected_digest)
        with self.assertRaises(PolicyViolationError):
            self.engine.apply_deliverable(self.project, rerun.task.task_id, confirm=True)
        self.assertEqual(self.store.get_task(original.task_id), original)

    def test_rerun_replaces_explicit_team_worker_keys(self):
        original = self.run_original(
            prompt="TEAM: Review the fixture", subtasks=[SubtaskSpec("Review", idempotency_key="fixture-worker",
                                                                    idempotent=True)],
        ).task
        rerun = self.engine.rerun_task(original.task_id, project_path=self.project, confirm=True)
        self.assertEqual(rerun.task.status, TaskStatus.SUCCEEDED)
        [original_child] = self.store.list_child_tasks(original.task_id)
        [child] = self.store.list_child_tasks(rerun.task.task_id)
        self.assertEqual(original_child.idempotency_key, "fixture-worker")
        self.assertNotEqual(child.idempotency_key, original_child.idempotency_key)

    def test_export_is_private_redacted_jsonl_and_refuses_symlinks(self):
        task_id = self.run_original().task.task_id
        out = self.root / "events.jsonl"
        with self.store.transaction() as conn:
            conn.execute("UPDATE events SET created_at = '2000-01-01T00:00:00Z'")
            event_id = self.store.append_event("task.transitioned", "fixture", project_id=self.project_id,
                                               task_id=task_id, conn=conn)
            conn.execute(
                "UPDATE events SET created_at = ?, payload_json = ?, actor = ? WHERE event_id = ?",
                ("2025-01-01T12:00:00Z", json.dumps({"token": "private-value", "note": 'a "quote"\nand a newline'}),
                 "token=private-actor", event_id),
            )
        with patch.object(StateStore, "transaction", side_effect=AssertionError("unexpected write")):
            exported = self.cli("logs", "export", "--task", task_id, "--since", "2025-01-01T13:00:00+01:00",
                                "--out", str(out), use_engine=False)
        self.assertEqual(exported["exported"], 1)
        self.assertEqual(stat.S_IMODE(out.stat().st_mode), 0o600)
        [event] = [json.loads(line) for line in out.read_text().splitlines()]
        self.assertEqual(event["event_id"], event_id)
        self.assertEqual(event["payload"], {"token": "[REDACTED]", "note": 'a "quote"\nand a newline'})
        self.assertNotIn("private-actor", event["actor"])
        symlink = self.root / "linked-output"
        symlink.symlink_to(out)
        self.assertIn("Could not write journal export", self.cli("logs", "export", "--out", str(symlink), expected=1))
        self.assertEqual(json.loads(out.read_text()), event)

    def test_prune_protects_receipts_review_digest_and_nonterminal_events(self):
        terminal = self.run_original().task
        session = self.store.create_director_session(self.project_id, "original", terminal.mode)
        pending, _ = self.store.create_task(
            project_id=self.project_id, session_id=session.session_id, director_provider="original",
            assigned_provider="original", role=terminal.role, mode=terminal.mode, description="Pending fixture",
            working_dir=str(self.project),
        )
        with self.store.transaction() as conn:
            receipts = {
                self.store.append_event(kind, "fixture", project_id=self.project_id, task_id=terminal.task_id,
                                        payload={"manifest_sha256": "a" * 64}, conn=conn)
                for kind in ("deliverable.applied", "checkpoint.review_required", "task.transitioned")
            }
            conn.execute("UPDATE events SET created_at = '2020-01-01T00:00:00Z'")
            recent = self.store.append_event("task.transitioned", "fixture", project_id=self.project_id,
                                            task_id=terminal.task_id, conn=conn)
            conn.execute("UPDATE events SET created_at = '2025-01-01T00:00:00Z' WHERE event_id = ?", (recent,))
        pending_events = self.store.list_events(task_id=pending.task_id)
        global_events = self.store.list_events(event_type="project.registered")
        all_events = self.store.list_events()
        prune_args = ("logs", "prune", "--before", "2025-01-01T00:00:00Z")
        with patch.object(StateStore, "transaction", side_effect=AssertionError("unexpected write")):
            dry_run = self.cli(*prune_args, use_engine=False)
        self.assertEqual(self.store.list_events(), all_events)
        self.assertTrue(dry_run["dry_run"])
        self.assertGreater(dry_run["count"], 0)
        pruned = self.cli(*prune_args, "--confirm")
        self.assertEqual(pruned, {"dry_run": False, "count": dry_run["count"]})
        self.assertEqual(self.store.list_events(task_id=pending.task_id), pending_events)
        self.assertEqual(self.store.list_events(event_type="project.registered"), global_events)
        self.assertEqual({event["event_id"] for event in self.store.list_events(task_id=terminal.task_id)},
                         receipts | {recent})
