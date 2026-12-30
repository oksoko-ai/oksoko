"""Offline integration coverage for the three explicit owner workflows."""

from __future__ import annotations

import io
import json
import os
import sqlite3
import sys
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, redirect_stderr, redirect_stdout
from decimal import Decimal
from pathlib import Path
from unittest.mock import patch

from oksoko import spend_ledger
from oksoko.adapters.codex import CodexAdapter
from oksoko.adapters.fake import FakeAdapter, FakeScriptStep
from oksoko.adapters.registry import AdapterRegistry
from oksoko.cli import main
from oksoko.config import resolve_paths
from oksoko.core import OksokoEngine
from oksoko.models import AgentProfile, Availability, PermissionScope, QuotaSnapshot, QuotaWindow
from oksoko.platform import get_platform
from oksoko.spend_ledger import SpendCapExceeded, SpendCaps, SpendLedger
from test_v058_warm_codex_pilot import _FAKE_SERVER


def quota(name, pct=80):
    return QuotaSnapshot(name, Availability.AVAILABLE, windows=(QuotaWindow("daily", remaining_pct=pct),))


class WorkflowCase(unittest.TestCase):
    def setUp(self):
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.enterContext(patch.dict(os.environ, HOME=str(self.home), OKSOKO_HOME=str(self.home / "state"),
                                     OKSOKO_MANAGED="", OKSOKO_MANAGED_ROLE=""))
        self.root = self.home / "project"
        self.root.mkdir()
        self.alpha = FakeAdapter("alpha", quota_snapshot=quota("alpha"))
        self.beta = FakeAdapter("beta", quota_snapshot=quota("beta"))
        self.registry = AdapterRegistry([self.alpha, self.beta])
        self.engine = OksokoEngine(paths=resolve_paths(self.home / "state"), registry=self.registry)
        self.project = self.engine.init_project(self.root, allowed_providers=["alpha", "beta", "codex-work"])

    def cli(self, *args, expected=0, path=None):
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            try:
                code = main(["--project", str(path or self.root), "--json", *args], engine=self.engine)
            except SystemExit as exc:
                code = exc.code
        self.assertEqual(code, expected, err.getvalue() + out.getvalue())
        return json.loads(out.getvalue())


class ArenaTests(WorkflowCase):
    arena = ("arena", "private task", "--candidate", "alpha@fake-model:high", "--baseline", "beta",
             "--require", "one", "--require", "two", "--seed", "8")

    def test_blinded_same_prompt_scoring_and_real_options(self):
        self.alpha.enqueue(FakeScriptStep(stdout="one two from alpha"))
        self.beta.enqueue(FakeScriptStep(stdout="one from beta"))
        parse = self.alpha.parse_output

        def with_usage(proc):
            result = parse(proc)
            result.raw_metadata["usage_tokens"] = 23
            return result

        with patch.object(self.alpha, "parse_output", side_effect=with_usage):
            report = self.cli(*self.arena, "--confirm")
        task = report["tasks"][0]
        self.assertEqual(report["head_to_head"][0]["wins"], 1)
        self.assertTrue(task["candidates"][0]["passed"])
        self.assertFalse(task["baseline"]["passed"])
        self.assertEqual([check["status"] for check in task["baseline"]["acceptance"]["results"]],
                         ["passed", "failed"])
        self.assertEqual(task["candidates"][0]["usage_tokens"], 23)
        self.assertIsNone(task["baseline"]["usage_tokens"])
        for row in (*task["candidates"], task["baseline"]):
            self.assertEqual(row["status"], "evaluated")
            self.assertGreaterEqual(row["duration_seconds"], 0)
        for private in ("alpha", "beta", "fake-model", "private task", "one from", "provider_by_label"):
            self.assertNotIn(private, json.dumps(report))
        self.assertEqual(len(self.alpha.calls), 1)
        self.assertEqual(len(self.beta.calls), 1)
        call = self.alpha.calls[0]
        self.assertEqual((call.model, call.effort), ("fake-model", "high"))
        self.assertEqual(call.permission_scope, PermissionScope.CHAT_ONLY)
        self.assertEqual(call.prompt, self.beta.calls[0].prompt)
        for text in ("private task", "one", "two"):
            self.assertIn(text, call.prompt)
        self.assertFalse((self.engine.paths.data_dir / "simulated-spend").exists())

    def test_explicit_only_and_invalid_roster_never_probes_or_launches(self):
        with patch.object(self.engine, "refresh_quotas") as probes:
            self.cli(*self.arena, expected=1)
            self.cli(*self.arena, "--confirm", "--candidate", "beta", expected=1)
            self.cli(*self.arena, "--confirm", "--candidate", "beta@default", expected=1)
            self.cli(*self.arena, "--confirm", "--candidate", "forbidden", expected=1)
            self.cli(*self.arena, "--confirm", "--scope", "workspace_write", expected=2)
            with patch.dict(os.environ, OKSOKO_MANAGED_ROLE="worker"):
                self.cli(*self.arena, "--confirm", expected=1)
            probes.assert_not_called()
        self.cli("run", "private task", "--mode", "solo", "--agent", "alpha", "--scope", "chat_only")
        self.assertEqual([len(a.calls) for a in (self.alpha, self.beta)], [1, 0])

    def test_reserve_denial_never_reassigns_an_option(self):
        self.engine.update_project_config(self.root, quota_reserves={"alpha": 50})
        self.alpha.set_quota_snapshot(quota("alpha", 10))
        self.beta.enqueue(FakeScriptStep(stdout="one two"))
        report = self.cli(*self.arena, "--scope", "read_only", "--confirm", expected=1)
        self.assertEqual(report["tasks"][0]["candidates"][0]["status"], "permission_denied")
        self.assertTrue(report["tasks"][0]["baseline"]["passed"])
        self.assertEqual(self.alpha.calls, [])
        self.assertEqual(len(self.beta.calls), 1)
        self.assertEqual(self.beta.calls[0].permission_scope, PermissionScope.READ_ONLY)

    def test_two_models_on_one_profile_and_no_resend_after_a_provider_failure(self):
        self.alpha.enqueue(FakeScriptStep(stdout="one two"))
        self.alpha.enqueue(FakeScriptStep(returncode=1, stderr="fixture failure"))
        self.beta.enqueue(FakeScriptStep(stdout="one two"))
        report = self.cli(*self.arena, "--candidate", "alpha@fixture-model:low", "--confirm", expected=1)
        self.assertCountEqual([(call.model, call.effort) for call in self.alpha.calls],
                              [("fake-model", "high"), ("fixture-model", "low")])
        self.assertEqual(len(self.beta.calls), 1)
        self.assertCountEqual([row["status"] for row in report["tasks"][0]["candidates"]],
                              ["evaluated", "dispatch_failed"])
        self.assertNotIn("fixture failure", json.dumps(report))


@unittest.skipUnless(os.name == "posix", "Uses a POSIX executable app-server fixture")
class WarmTests(WorkflowCase):
    warm = ("warm-codex", "--profile", "codex-work", "--idempotency-key", "private-pair")

    def setUp(self):
        super().setUp()
        config = self.home / "work-profile"
        config.mkdir()
        self.wire = self.home / "calls.jsonl"
        binary = self.home / "codex"
        script = _FAKE_SERVER.replace('trace = Path("wire.jsonl")', f'trace = Path({str(self.wire)!r})')
        script = script.replace('prompt = params["input"][0]["text"]',
                                'prompt = params["input"][0]["text"].split("Subtask:\\n")[-1]')
        script = script.replace("thread = None", f'assert os.environ["CODEX_HOME"] == {str(config)!r}\n'
                                'assert os.environ["OKSOKO_MANAGED_ROLE"] == "worker"\nthread = None')
        binary.write_text(f"#!{sys.executable}\n" + script, encoding="utf-8")
        binary.chmod(0o700)
        adapter = CodexAdapter(config_root=config)
        self.registry.register(adapter, profile=AgentProfile("codex-work", "codex", "codex", auth_profile="codex-work"))
        self.enterContext(patch.object(adapter, "_find_binary", return_value=str(binary)))
        self.enterContext(patch.object(adapter, "native_version", return_value="codex-cli 0.172.0"))
        self.login = self.enterContext(patch("oksoko.adapters.codex.run_probe_cmd",
                                             return_value=(0, "Logged in using ChatGPT", "")))
        self.probe = self.enterContext(patch.object(adapter, "probe_quota_for", return_value=quota("codex")))
        self.cold = self.enterContext(patch.object(adapter, "execute"))

    def trace(self):
        return [json.loads(line) for line in self.wire.read_text().splitlines()]

    def test_unsupported_pipe_fails_before_provider_checks(self):
        with patch("oksoko.workflow_cli.os.set_blocking", side_effect=OSError, create=True):
            reply = self.cli(*self.warm, "first", "second", "--confirm", expected=1)
        self.assertIn("nonblocking pipe support", reply["error"])
        self.probe.assert_not_called()
        self.login.assert_not_called()
        self.assertFalse(self.wire.exists())

    def test_same_process_and_thread_two_separate_managed_grants(self):
        result = self.cli(*self.warm, "first", "second", "--confirm")
        self.assertEqual([row["output"] for row in result["turns"]], ["Final\n\nsecond message"] * 2)
        self.assertNotIn("private-pair", json.dumps(result))
        self.assertEqual(len({row["receipt_id"] for row in result["turns"]}), 2)
        self.assertEqual(len({pid for pid, _, _ in self.trace()}), 1)
        self.assertFalse(get_platform().is_process_group_alive(self.trace()[0][0]))
        self.assertEqual([method for _, method, _ in self.trace()].count("thread/start"), 1)
        self.assertEqual([chat for _, method, chat in self.trace() if method == "turn/start"], [True, True])
        tasks = self.engine.store.list_tasks(project_id=self.project.project_id)
        self.assertEqual(len(tasks), 2)
        for task in tasks:
            attempt, = self.engine.store.list_attempts(task.task_id)
            self.assertTrue(attempt["launch_authorized"] and attempt["launch_acknowledged"])
            self.assertEqual(attempt["provider"], "codex-work")
        self.cold.assert_not_called()
        self.assertEqual(list(self.root.iterdir()), [])

    def test_uncertain_second_turn_is_never_replayed(self):
        args = (*self.warm, "first", "drop-after-ack", "--scope", "read_only", "--confirm")
        result = self.cli(*args, expected=1)
        self.assertEqual([row["state"] for row in result["turns"]], ["completed", "outcome_unknown"])
        before = self.trace()
        self.assertEqual([chat for _, method, chat in before if method == "turn/start"], [False, False])
        self.engine = OksokoEngine(paths=self.engine.paths, registry=self.registry)
        self.assertIn("outcome_unknown", self.cli(*args, expected=1)["error"])
        self.assertEqual(before, self.trace())
        self.cold.assert_not_called()

    def test_expiry_stops_without_opening_a_new_process(self):
        result = self.cli(*self.warm, "first", "second", "--confirm", "--idle-ttl", "1e-9", expected=1)
        self.assertEqual(result["status"], "stopped")
        self.assertIn("no longer available", result["error"])
        methods = [method for _, method, _ in self.trace()]
        self.assertEqual(methods.count("turn/start"), 1)
        self.assertEqual(methods.count("initialize"), 1)
        self.cold.assert_not_called()

    def test_second_turn_rechecks_quota_at_the_launch_gate(self):
        authorize = self.engine._authorize_launch
        grants = []

        def gate(*args, **kwargs):
            grants.append(args[0])
            if len(grants) == 2:
                self.engine.set_quota_snapshot(QuotaSnapshot("codex-work", Availability.EXHAUSTED))
            return authorize(*args, **kwargs)

        with patch.object(self.engine, "_authorize_launch", side_effect=gate):
            self.cli(*self.warm, "first", "second", "--confirm", expected=1)
        self.assertEqual(len(grants), 2)
        self.assertEqual([m for _, m, _ in self.trace()].count("turn/start"), 1)
        self.cold.assert_not_called()
        self.assertEqual(self.alpha.calls + self.beta.calls, [])

    def test_project_approval_change_between_turns_stops_the_pair(self):
        delegate = self.engine.delegate_subtask

        def revoke(**kwargs):
            result = delegate(**kwargs)
            self.engine.update_project_config(self.root, allowed_providers=["alpha"])
            return result

        with patch.object(self.engine, "delegate_subtask", side_effect=revoke):
            stopped = self.cli(*self.warm, "first", "second", "--confirm", expected=1)
        self.assertEqual(stopped["status"], "stopped")
        self.assertEqual([turn["state"] for turn in stopped["turns"]], ["completed"])
        self.assertEqual([m for _, m, _ in self.trace()].count("turn/start"), 1)
        self.cold.assert_not_called()

    def test_refuse_writes_wrong_profile_missing_approval_and_paid_billing(self):
        args = (*self.warm, "first", "second")
        self.cli(*args, expected=1)
        self.cli(*args, "--confirm", "--scope", "workspace_write", expected=2)
        self.cli(*args, "--confirm", "--profile", "alpha", expected=1)
        self.cli(*args, "--confirm", "--idle-ttl", "nan", expected=1)
        with patch.object(self.engine.config, "os_readonly_sandbox", True):
            self.cli(*args, "--confirm", expected=1)
        self.probe.assert_not_called()
        self.login.return_value = (0, "Logged in using API key", "")
        self.cli(*args, "--confirm", expected=1)
        self.assertFalse(self.wire.exists())
        self.cold.assert_not_called()


class SpendTests(WorkflowCase):
    base = ("spend", "simulate", "éA", "--task", "private-task", "--idempotency-key", "private-call",
            "--unit-price", "0.1")
    caps = ("--task-cap", "0.3", "--day-cap", "0.3", "--project-cap", "0.3")

    def test_zero_defaults_each_cap_before_meter_and_restart_replay(self):
        with patch.object(spend_ledger, "_offline_meter", wraps=spend_ledger._offline_meter) as meter:
            with patch.object(self.engine, "refresh_quotas") as probes:
                self.cli(*self.base, expected=1)
                for scope in ("task", "day", "project"):
                    result = self.cli(*self.base, *self.caps, f"--{scope}-cap", "0.29", expected=1)
                    self.assertIn(scope, result["error"])
                meter.assert_not_called()
                first = self.cli(*self.base, *self.caps)
                self.assertEqual(Decimal(first["maximum"]), Decimal("0.3"))
                self.assertEqual(Decimal(first["actual"]), Decimal("0.2"))
                self.assertFalse(first["replayed"])
                probes.assert_not_called()
            self.engine = OksokoEngine(paths=self.engine.paths, registry=self.registry)
            self.assertTrue(self.cli(*self.base, *self.caps)["replayed"])
            self.cli(*self.base, *self.caps, "--task", "another-task", expected=1)
            self.cli(*self.base, *self.caps, "--idempotency-key", "new", expected=1)
            self.assertEqual(meter.call_count, 1)
            other = self.home / "other"
            other.mkdir()
            self.cli(*self.base, *self.caps, path=other, expected=1)
            self.engine.init_project(other, allowed_providers=["alpha"])
            self.assertFalse(self.cli(*self.base, *self.caps, path=other)["replayed"])
            self.assertEqual(meter.call_count, 2)
        self.assertEqual(self.alpha.calls + self.beta.calls, [])
        with closing(sqlite3.connect(self.engine.paths.data_dir / "simulated-spend" / "spend.db")) as db:
            dump = "\n".join(db.iterdump())
            for secret in ("private-task", "private-call", "éA"):
                self.assertNotIn(secret, dump)

    def test_simultaneous_fresh_connections_meter_once(self):
        start = threading.Barrier(6, timeout=10)
        directory = self.home / "sim"

        def attempt(index):
            start.wait()
            ledger = SpendLedger(directory, self.project.project_id, caps=SpendCaps(1, 1, 1))
            return ledger.simulate("task", "single-key", "abc", Decimal("0.3"))

        with patch.object(spend_ledger, "_offline_meter", wraps=spend_ledger._offline_meter) as meter:
            with ThreadPoolExecutor(max_workers=6) as pool:
                results = list(pool.map(attempt, range(6)))
            self.assertEqual(meter.call_count, 1)
        self.assertEqual(sum(not r.replayed for r in results), 1)
        ledger = SpendLedger(directory, self.project.project_id, caps=SpendCaps(1, 1, 1))
        self.assertEqual(ledger.summary().settled, Decimal("0.9"))
        with self.assertRaises(SpendCapExceeded):
            ledger.simulate("task", "next", "abc", Decimal("0.3"))

    def test_simulated_day_rollover_preserves_task_project_and_key(self):
        ledger = SpendLedger(self.home / "sim", "project", caps=SpendCaps(1, 1, 2))
        with patch("oksoko.spend_ledger.time.time", return_value=86399):
            ledger.simulate("a", "first", "x", Decimal(1))
            with self.assertRaisesRegex(SpendCapExceeded, "day"):
                ledger.simulate("b", "second", "x", Decimal(1))
        with patch("oksoko.spend_ledger.time.time", return_value=86400):
            self.assertTrue(ledger.simulate("a", "first", "x", Decimal(1)).replayed)
            with self.assertRaisesRegex(SpendCapExceeded, "task"):
                ledger.simulate("a", "third", "x", Decimal(1))
            ledger.simulate("b", "second", "x", Decimal(1))
        with patch("oksoko.spend_ledger.time.time", return_value=172800):
            with self.assertRaisesRegex(SpendCapExceeded, "project"):
                ledger.simulate("c", "third", "x", Decimal(1))


if __name__ == "__main__":
    unittest.main()
