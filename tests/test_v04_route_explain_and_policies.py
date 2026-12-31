"""Offline checks for policy admission and read-only route explanations."""

import io
import json
import os
import sqlite3
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from hashlib import sha256
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
from uuid import uuid4

from oksoko.adapters.fake import FakeAdapter
from oksoko.adapters.openai_compat import OpenAICompatLocalAdapter
from oksoko.adapters.registry import AdapterRegistry
from oksoko.billing import BillingEvidence
from oksoko.cli import main as cli_main
from oksoko.config import resolve_paths
from oksoko.conversation import ConversationService
from oksoko.core import OksokoEngine, PolicyViolationError, SubtaskSpec
from oksoko.mcp_server import _WRITE_TOOLS
from oksoko.models import Availability, Mode, QuotaSnapshot, QuotaWindow, TaskStatus, utc_now_iso
from oksoko.store import StateStore
from oksoko.work import WorkService


class RoutingPolicyTests(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.home = root / "state"
        self.project = root / "project"
        self.project.mkdir()
        self.paths = resolve_paths(self.home)
        self.enterContext(patch.dict(os.environ, {"OKSOKO_MANAGED_ROLE": "", "OKSOKO_HOME": str(self.home)}))
        self.account = "private-fixture@example.invalid"
        self.adapters = {}
        for name, billing, remaining in (
            ("paid", "paid_api", 99), ("subscription", "subscription", 90),
            ("free", "free", 80), ("local-test", "local", 70), ("unverified", "unknown", 97),
        ):
            self.adapters[name] = FakeAdapter(name, billing=BillingEvidence(billing), quota_snapshot=QuotaSnapshot(
                name, Availability.AVAILABLE, account_scope=self.account, windows=(QuotaWindow("5h", remaining),),
            ))
        self.registry = AdapterRegistry(list(self.adapters.values()))
        self.engine = OksokoEngine(paths=self.paths, registry=self.registry)
        self.project_id = self.engine.init_project(self.project, allowed_providers=list(self.adapters)).project_id
        for adapter in self.adapters.values():
            self.engine.set_quota_snapshot(adapter.probe_quota())

    def explain(self, **kwargs):
        report = self.engine.explain_route(self.project, **kwargs)
        return report, {candidate["provider"]: candidate for candidate in report["candidates"]}

    def test_billing_modes_and_exclusion_reasons(self):
        cases = (
            ("MAX_QUOTA", "subscription", {"subscription", "free", "local-test"}),
            ("SUBSCRIPTION_ONLY", "subscription", {"subscription"}),
            ("FREE_ONLY", "free", {"free", "local-test"}),
            ("LOCAL_ONLY", "local-test", {"local-test"}),
            ("AUTO", "subscription", {"subscription", "free", "local-test"}),
        )
        for policy, selected, eligible in cases:
            with self.subTest(policy=policy):
                report, candidates = self.explain(routing_policy=policy)
                self.assertEqual(report["effective_policy"], policy)
                self.assertEqual(report["selected_provider"], selected)
                self.assertEqual({name for name, entry in candidates.items() if entry["eligible"]}, eligible)
                self.assertEqual(candidates["paid"]["admission_status"], "paid_session")
                for name, entry in candidates.items():
                    self.assertEqual(entry["rejection_reason"] is None, name in eligible)
                    self.assertEqual(entry["account_scope_hash"], sha256(self.account.encode()).hexdigest())
                self.assertEqual(candidates["local-test"]["billing_class"], "local")
                self.assertNotIn(self.account, json.dumps(report))
        _, candidates = self.explain(routing_policy="FREE_ONLY")
        self.assertIn("FREE_ONLY does not allow billing class subscription", candidates["subscription"]["rejection_reason"])

    def test_policy_is_enforced_at_launch_and_auto_respects_reserves(self):
        self.engine.update_project_config(self.project, routing_policy="FREE_ONLY", quota_reserves={"free": 80})
        report, candidates = self.explain()
        self.assertEqual(report["selected_provider"], "local-test")
        self.assertEqual(candidates["free"]["admission_status"], "reserved_for_critical")
        with self.assertRaisesRegex(PolicyViolationError, "FREE_ONLY does not allow billing class subscription"):
            self.engine.run_managed_task(project_path=self.project, prompt="Check routing", director_provider="subscription")
        run = self.engine.run_managed_task(project_path=self.project, prompt="Check routing")
        self.assertEqual(run.task.status, TaskStatus.SUCCEEDED)
        self.assertEqual(run.director_provider, "local-test")
        self.assertEqual(len(self.adapters["local-test"].calls), 1)
        for name in {"paid", "subscription", "free", "unverified"}:
            self.assertEqual(self.adapters[name].calls, [])

        self.engine.update_project_config(self.project, routing_policy="AUTO", quota_reserves={"subscription": 90})
        report, candidates = self.explain()
        self.assertEqual(report["selected_provider"], "local-test")
        self.assertEqual(candidates["subscription"]["admission_status"], "reserved_for_critical")

    def test_local_adapter_permissions_still_apply(self):
        local_name = "local-loopback"
        local = OpenAICompatLocalAdapter(local_name, base_url="http://127.0.0.1:1", model="local-model")
        self.registry.register(local)
        project = self.engine.update_project_config(
            self.project, allowed_providers=[local_name], routing_policy="LOCAL_ONLY",
        )
        report, candidates = self.explain()
        self.assertIsNone(report["selected_provider"])
        self.assertEqual(candidates[local_name]["billing_class"], "local")
        self.assertIn("director_capable", candidates[local_name]["rejection_reason"])

        parent = self.engine.store.create_director_session(project.project_id, "fixture-director", Mode.TEAM)
        self.addCleanup(self.engine.store.release_session, parent.session_id)

        def respond(_payload, _deadline, _interrupted, authorize):
            authorize(lambda: None)
            return 200, b'{"choices":[{"message":{"role":"assistant","content":"Local fixture."}}]}', None

        with patch.object(local, "_post", side_effect=respond) as transport:
            result = self.engine.delegate_subtask(
                project_path=self.project, parent_session_id=parent.session_id,
                parent_fencing_token=parent.fencing_token, parent_task_id=None, spec=SubtaskSpec("Local task"),
            )
        transport.assert_called_once()
        self.assertEqual(result["status"], "succeeded")
        self.assertEqual(result["provider"], local_name)

    def test_model_effort_compatibility(self):
        report, candidates = self.explain(mode=Mode.TEAM, scope="workspace_write", model="fixture-model", effort="xhigh")
        self.assertIsNone(report["selected_provider"])
        self.assertEqual(report["effective_scope"], "read_only")
        self.assertFalse(candidates["subscription"]["model_effort_compatible"])
        self.assertEqual(candidates["subscription"]["admission_status"], "incompatible_model_effort")
        self.assertIn("requested effort", candidates["subscription"]["rejection_reason"])

    def test_max_quality_uses_verified_comparable_outcomes_and_falls_back(self):
        self.engine.update_project_config(
            self.project, allowed_providers=["paid", "subscription", "local-test"], routing_policy="MAX_QUALITY",
        )
        report, _ = self.explain(prompt="Summarize this")
        self.assertEqual(report["selected_provider"], "subscription")
        work = WorkService(ConversationService(self.engine), start=False)
        self.addCleanup(work.close)

        def seed_outcomes(**binding):
            for provider, passed in (("paid", True), ("subscription", False), ("local-test", True)):
                for _ in range(3):
                    job_id = work.submit(None, {
                        "text": "Summarize this", "mode": "auto", "request_id": uuid4().hex, **binding,
                    })["id"]
                    task_id = uuid4().hex
                    work.record_metrics([{
                        "attempt_id": uuid4().hex, "work_id": job_id, "stage": "author", "task_id": task_id,
                        "category": "analysis:summary", "role": "director", "provider": provider, "duration_seconds": 1,
                        "quota_points": None, "tokens": None, "created_at": utc_now_iso(),
                    }])
                    work.record_verdict(job_id, task_id, passed, verifier="fixed_tests")

        seed_outcomes()
        report, _ = self.explain(mode=Mode.CHAT, prompt="Summarize this")
        self.assertEqual(report["selected_provider"], "subscription")
        self.assertEqual(report["confidence"], "normalized_known")

        seed_outcomes(workspace_id=self.project_id)
        for scope in ("read_only", "workspace_write"):
            report, _ = self.explain(prompt="Summarize this", scope=scope)
            self.assertEqual(report["selected_provider"], "subscription")
            self.assertEqual(report["confidence"], "normalized_known")
        report, candidates = self.explain(mode=Mode.CHAT, prompt="Summarize this")
        self.assertEqual(report["selected_provider"], "local-test")
        self.assertEqual(report["confidence"], "measured_performance")
        self.assertIn("3 comparable verified outcomes (100% passed)", report["reason"])
        self.assertFalse(candidates["paid"]["eligible"])
        for kwargs in ({"prompt": "Review this"}, {"prompt": "Summarize this", "effort": "high"}):
            report, _ = self.explain(mode=Mode.CHAT, **kwargs)
            self.assertEqual(report["selected_provider"], "subscription")
            self.assertEqual(report["confidence"], "normalized_known")
        self.engine.update_project_config(self.project, quota_reserves={"local-test": 70})
        report, candidates = self.explain(mode=Mode.CHAT, prompt="Summarize this")
        self.assertEqual(report["selected_provider"], "subscription")
        self.assertEqual(candidates["local-test"]["admission_status"], "reserved_for_critical")

    def state_files(self):
        return {path.relative_to(self.home): path.read_bytes() for path in self.home.rglob("*") if path.is_file()}

    def test_cli_reads_without_writes_or_provider_launches(self):
        before = self.state_files()
        output = io.StringIO()
        with redirect_stdout(output), patch.object(OksokoEngine, "_safe_execute_adapter", side_effect=AssertionError), \
                patch.object(AdapterRegistry, "safe_probe_quota", side_effect=AssertionError):
            self.assertEqual(cli_main(["--project", str(self.project), "route", "explain", "--json",
                                       "--mode", "chat", "--policy", "LOCAL_ONLY"]), 0)
        report = json.loads(output.getvalue())
        self.assertEqual(report["project_id"], self.project_id)
        self.assertEqual(report["effective_scope"], "chat_only")
        self.assertEqual(self.state_files(), before)

        reader = OksokoEngine(paths=self.paths, registry=self.registry, read_only=True)
        self.assertIsInstance(reader.store, StateStore)
        with self.assertRaises(sqlite3.OperationalError), reader.store.transaction() as tx:
            tx.execute("DELETE FROM projects")
        before = self.state_files()
        with redirect_stdout(io.StringIO()):
            self.assertEqual(cli_main(["--project", str(self.project), "route", "explain", "--json"], engine=reader), 0)
        self.assertEqual(self.state_files(), before)
        self.assertTrue(all(not adapter.calls for adapter in self.adapters.values()))

    def test_cli_without_state_creates_nothing(self):
        missing = self.home.parent / "missing-state"
        with patch.dict(os.environ, {"OKSOKO_HOME": str(missing)}), redirect_stderr(io.StringIO()):
            self.assertEqual(cli_main(["--project", str(self.project), "route", "explain", "--json"]), 1)
        self.assertFalse(missing.exists())

    def test_mcp_read_only_exposes_explanation_for_bound_project(self):
        other = self.project.parent / "other"
        other.mkdir()
        self.engine.init_project(other, allowed_providers=["paid"])
        tool = "oksoko_route_explain"
        self.assertNotIn(tool, _WRITE_TOOLS)
        frames = [
            ("initialize", {}), ("tools/list", {}),
            ("tools/call", {"name": tool, "arguments": {"policy": "FREE_ONLY"}}),
            ("tools/call", {"name": tool, "arguments": {"project_path": str(other)}}),
        ]
        incoming = io.BytesIO(b"".join(json.dumps({
            "jsonrpc": "2.0", "id": index, "method": method, "params": params,
        }).encode() + b"\n" for index, (method, params) in enumerate(frames)))
        outgoing = io.BytesIO()
        reader = OksokoEngine(paths=self.paths, registry=self.registry, read_only=True)
        before = self.state_files()
        with patch("sys.stdin", SimpleNamespace(buffer=incoming)), patch("sys.stdout", SimpleNamespace(buffer=outgoing)):
            self.assertEqual(cli_main(["--project", str(self.project), "mcp-serve", "--read-only"], engine=reader), 0)
        _, listed, called, refused = map(json.loads, outgoing.getvalue().splitlines())
        self.assertIn(tool, {spec["name"] for spec in listed["result"]["tools"]})
        self.assertTrue(refused["result"]["isError"])
        self.assertIn("access", refused["result"]["content"][0]["text"])
        report = json.loads(called["result"]["content"][0]["text"])
        self.assertEqual(report["project_id"], self.project_id)
        self.assertEqual(report["selected_provider"], "free")
        self.assertEqual(self.state_files(), before)
