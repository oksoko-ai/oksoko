"""Offline regressions for the second v0.6.5 core and panel audit."""

import json
import os
import shlex
import sqlite3
import sys
import tempfile
import unittest
from contextlib import closing, contextmanager
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import Mock, call, patch

from oksoko import git_utils
from oksoko.adapters.base import AdapterDiscovery, ModelOption
from oksoko.adapters.codex import CodexAdapter, parse_codex_rate_limits_response
from oksoko.adapters.context import ProviderContextError
from oksoko.adapters.fake import FakeAdapter
from oksoko.adapters.registry import AdapterRegistry
from oksoko.billing import BillingEvidence
from oksoko.config import GlobalConfig, global_config_lock, resolve_paths, save_global_config
from oksoko.core import OksokoEngine
from oksoko.models import AgentProfile, Availability, ErrorKind, Mode, QuotaSnapshot, QuotaWindow, TaskStatus
from oksoko.quota import merge_quota_observation
from oksoko.runner import ProcessResult, ProcessRunner
from oksoko.web import deliverable_preview_payload
from tests import test_v04_onboarding_and_remote as panel


class CoreAuditTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.home = self.root / "home"
        self.home.mkdir(mode=0o700)
        self.repo = self.root / "project"
        self.repo.mkdir()
        self.enterContext(patch.dict(os.environ, {"HOME": str(self.home), "PATH": os.defpath}, clear=True))
        self.paths = resolve_paths(self.root / "state")

    def git(self, *args, cwd=None):
        result = git_utils._run_git(list(args), cwd or self.repo, isolated_config=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        return result.stdout.strip()

    def init_git(self):
        self.git("init", "--template=", "-b", "main")
        (self.repo / "tracked.txt").write_text("original\n")
        self.git("add", "tracked.txt")
        self.git("-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid", "commit", "-m", "Fixture")

    def test_only_verified_personal_codex_plans_clear_elapsed_runtime_hold_without_permission(self):
        for plan, seat, permission, clears in (
            ("plus", None, {}, True),
            ("pro", None, {}, True),
            ("enterprise", "seat", {}, False),
            ("enterprise", "seat", {"ordinaryUsageAllowed": True}, True),
            ("team", None, {}, False),
            (None, None, {}, False),
            ("unrecognized", None, {}, False),
            ("plus", "seat", {}, False),
            ("plus", None, {"ordinaryUsageAllowed": None}, False),
        ):
            with self.subTest(plan=plan, seat=seat, permission=permission):
                probe = parse_codex_rate_limits_response(
                    {"rateLimits": {"planType": plan, "primary": {"usedPercent": 10}}, **permission},
                    quota_account=("codex:fixture", seat),
                )
                probe = replace(probe, auth_profile="default")
                now = datetime.now(timezone.utc)
                hold = replace(
                    probe, availability=Availability.EXHAUSTED, source="runtime_error_signal",
                    ordinary_usage_allowed=None, observed_at=(now - timedelta(hours=2)).isoformat(),
                    windows=(QuotaWindow("5h", remaining_pct=0, reset_at=(now - timedelta(hours=1)).isoformat()),),
                )
                self.assertEqual(merge_quota_observation(hold, probe, now), probe if clears else hold)

    def test_explicit_native_model_catalog_runs_before_config_and_writer_locks(self):
        adapter = CodexAdapter()
        engine = OksokoEngine(paths=self.paths, registry=AdapterRegistry([adapter]))
        engine.init_project(self.repo, allowed_providers=[adapter.name])
        discovery = AdapterDiscovery(
            adapter.name, True, sys.executable, "fixture", True, "fixture", adapter.capabilities(),
            billing=BillingEvidence("subscription"),
        )
        lock_held = False
        check_identity_at_gate = Mock()
        project_contexts = []

        @contextmanager
        def config_lock(paths):
            nonlocal lock_held
            with global_config_lock(paths):
                lock_held = True
                try:
                    yield
                finally:
                    lock_held = False

        def check_identity():
            if lock_held:
                check_identity_at_gate()

        def capture_context(cwd, *, project_root=None, **_kwargs):
            context = Mock(cwd=cwd, binary=sys.executable, env={})
            context.verify.side_effect = check_identity
            if project_root is not None:
                project_contexts.append(context)
            return context

        def catalog(context, _discovery):
            self.assertFalse(lock_held)
            with closing(sqlite3.connect(engine.store.db_path, timeout=0)) as writer:
                writer.execute("BEGIN IMMEDIATE")
                writer.rollback()
            return (ModelOption("fixture-live-model", ("high",)),)

        record = "\n".join(json.dumps(item) for item in (
            {"type": "item.completed", "item": {"type": "agent_message", "text": "Fixture answer"}},
            {"type": "turn.completed", "usage": {}},
        ))
        with (
            patch("oksoko.core.global_config_lock", side_effect=config_lock),
            patch.object(adapter, "native_context", side_effect=capture_context),
            patch.object(adapter, "discover_native", return_value=discovery),
            patch.object(adapter, "live_model_catalog", side_effect=catalog) as list_models,
            patch.object(adapter, "_build_native_command", return_value=[sys.executable, "-Ic", f"print({record!r})"]),
        ):
            def run(prompt):
                return engine.run_managed_task(
                    project_path=self.repo, prompt=prompt, director_provider=adapter.name, mode=Mode.SOLO,
                    model="fixture-live-model", effort="high",
                )

            succeeded = run("Catalog fixture")
            self.assertEqual(succeeded.task.status, TaskStatus.SUCCEEDED, succeeded.task.error_message)
            self.assertTrue(any(c.args[0] in project_contexts for c in list_models.call_args_list))
            check_identity_at_gate.assert_called_once()

            check_identity_at_gate.side_effect = ProviderContextError("Fixture context changed")
            refused = run("Changed context")
            attempt, = engine.store.list_attempts(refused.task.task_id)
            self.assertFalse(attempt["launch_authorized"])
            self.assertNotEqual(refused.task.status, TaskStatus.SUCCEEDED)

    def test_git_status_ignores_unused_drivers_and_keeps_verified_preview_when_active(self):
        self.init_git()
        adapter = FakeAdapter("fixture")
        engine = OksokoEngine(paths=self.paths, registry=AdapterRegistry([adapter]))
        project = engine.init_project(self.repo, allowed_providers=[adapter.name])
        worktree = git_utils.create_isolated_worktree(self.repo, self.root / "trees", "fixture")
        (worktree.worktree_path / "tracked.txt").write_text("delivery\n")
        bundle = git_utils.capture_worktree_deliverable(
            worktree, self.paths.delivery_location(project.project_id), "fixture",
        )
        marker = self.root / "driver-ran"
        command = f"touch {shlex.quote(str(marker))}"
        for key in ("filter.fixture.clean", "filter.fixture.process", "diff.fixture.textconv", "core.fsmonitor"):
            self.git("config", key, command)
        attrs = self.repo / ".gitattributes"
        attrs.write_text("untracked.txt filter=fixture\ntracked.txt diff=fixture\n")

        def preview():
            return deliverable_preview_payload(
                engine.read_deliverable_patch(self.repo, "fixture", limit=4096, include_checkout_changes=True),
            )

        self.assertEqual(preview()["unrelated_changed_files"], [".gitattributes"])
        self.assertTrue(git_utils.inspect_git(self.repo, local_only=True).is_dirty)
        attrs.write_text("tracked.txt filter=fixture diff=fixture\n")
        os.utime(self.repo / "tracked.txt", (1_000_000_000, 1_000_000_000))
        refused = preview()
        self.assertIsNone(refused["unrelated_changed_files"])
        self.assertEqual(refused["manifest_sha256"], bundle.manifest_sha256)
        self.assertTrue(any(line["text"] == "+delivery" for line in refused["lines"]))
        with self.assertRaisesRegex(git_utils.GitError, "external Git filters"):
            git_utils.restore_deliverable(bundle.deliverable_dir, self.repo)
        attrs.write_text("untracked.txt filter=fixture\ntracked.txt diff=fixture\n")
        self.assertEqual(git_utils.restore_deliverable(bundle.deliverable_dir, self.repo), ["tracked.txt"])
        self.assertEqual((self.repo / "tracked.txt").read_text(), "delivery\n")
        self.assertFalse(marker.exists())

    def test_discarded_stderr_retains_a_middle_record_and_no_unclassified_evidence(self):
        runner = ProcessRunner(self.root, max_output_bytes=8192)
        padding = "x" * 12000
        for diagnostic, kind, retry in (
            ("HTTP 402 payment required\nRetry-after: 30", ErrorKind.QUOTA_EXHAUSTED, 30),
            ("noise from fixture\nRetry-after: 5", None, None),
        ):
            with self.subTest(kind=kind):
                proc = runner.run(
                    [sys.executable, "-Ic", "import sys; sys.stderr.write(sys.argv[1]); sys.exit(1)",
                     "\n".join((padding, diagnostic, padding))],
                    cwd=self.repo, retain_raw_output=False, log_name="fixture",
                )
                self.assertEqual((proc.stderr_error_kind, proc.stderr_retry_after_seconds), (kind, retry))
                self.assertEqual(proc.stderr, "")
                self.assertTrue(proc.stderr_truncated)
                self.assertNotIn(diagnostic, Path(proc.log_path).read_text())

    def test_codex_structured_terminal_reason_and_earlier_auth_outrank_stderr(self):
        adapter = CodexAdapter()

        def result(*records):
            return adapter.parse_output(ProcessResult(
                1, "\n".join(json.dumps(record) for record in records), "429 retry-after: 5",
                False, False, 0, 1,
            ))

        terminal = "429 quota exceeded, retry-after: 300"
        failed = {"type": "turn.failed", "error": {"message": terminal}}
        classified = result(failed)
        self.assertEqual((classified.error_kind, classified.retry_after_seconds, classified.error_message),
                         (ErrorKind.QUOTA_EXHAUSTED, 300, terminal))
        without_retry = result({"type": "turn.failed", "error": {"message": "429 quota exceeded"}})
        self.assertIsNone(without_retry.retry_after_seconds)
        auth = result({"type": "error", "message": "OAuth token refresh failed"}, failed)
        self.assertEqual((auth.error_kind, auth.retry_after_seconds), (ErrorKind.AUTH_REQUIRED, None))
        self.assertEqual(auth.error_message, "Native session refresh failed. Sign in again in the provider CLI.")

    def test_codex_refresh_failure_on_stdout_is_named_when_stderr_is_only_white_space(self):
        for stderr in ("", "\n", " \r\n\t"):
            with self.subTest(stderr=stderr):
                result = CodexAdapter().parse_output(ProcessResult(
                    1, "Error: failed to refresh the session token\n", stderr, False, False, 0, 1,
                ))
                self.assertEqual((result.error_kind, result.error_message), (
                    ErrorKind.AUTH_REQUIRED, "Native session refresh failed. Sign in again in the provider CLI."))

    def test_refresh_reinstates_identical_profile_readded_by_another_engine(self):
        profile_root = self.home / "profile"
        profile_root.mkdir(mode=0o700)
        spec = {"provider": "codex", "config_root": str(profile_root), "label": "Fixture"}
        name = "codex-fixture"
        save_global_config(self.paths, GlobalConfig(auth_profiles={name: spec}))
        engine = OksokoEngine(paths=self.paths)
        other = OksokoEngine(paths=self.paths)
        original = engine.registry.get(name)
        self.assertIsInstance(original, CodexAdapter)
        engine.remove_auth_profile(name, confirm=True)
        self.assertIsNone(engine.registry.get(name))
        other.add_auth_profile(name, **spec, confirm=True)
        engine.refresh_config()
        restored = engine.registry.get(name)
        self.assertIsInstance(restored, CodexAdapter)
        self.assertIsNot(restored, original)
        self.assertEqual(restored.config_root, profile_root)

    def test_bilingual_restore_procedure_matches_journal_locations(self):
        self.init_git()
        linked = self.root / "linked"
        self.git("worktree", "add", "-b", "linked", str(linked))
        self.assertEqual(git_utils._restore_state_path(self.repo), self.repo / ".git/.oksoko-restore")
        self.assertEqual(git_utils._restore_state_path(linked), self.repo / ".git/worktrees/linked/.oksoko-restore")
        root = Path(__file__).resolve().parents[1]
        for path, procedure in (
            ("KNOWN_LIMITATIONS.md", "use the Oksoko version that created the journal"),
            ("docs/tr/KNOWN_LIMITATIONS.md", "günlüğü oluşturan Oksoko sürümüyle"),
        ):
            with self.subTest(path=path):
                text = (root / path).read_text()
                for detail in (
                    "`.git/.oksoko-restore/active`",
                    "`<common-git-dir>/worktrees/<worktree-id>/.oksoko-restore/active`",
                    "`<checkout-root>/.oksoko-restore/active`", "`git rev-parse --absolute-git-dir`", procedure,
                ):
                    self.assertIn(detail, text)


class PanelAuditTests(panel.PanelHarness):
    def test_additive_routing_verifies_only_addition_and_preserves_existing_entries(self):
        path = self.projects / "first-site"
        self.engine.registry.register(FakeAdapter("uninstalled", installed=False))
        existing = ["uninstalled", "unverified"]
        project = self.engine.init_project(path, allowed_providers=existing)
        code, result, _ = self.request("POST", panel.VERIFY, {"providers": ["fixture"]})
        self.assertEqual(code, 200, result)
        self.assertTrue(result["providers"][0]["admitted"])
        request = {"project_id": project.project_id, "add_provider": "fixture"}
        code, result, _ = self.request("POST", panel.PLAN, request)
        self.assertEqual(code, 200, result)
        plan = result["plan"]
        self.assertEqual([item["name"] for item in plan["providers"]], ["fixture"])
        self.assertEqual(plan["changes"]["allowed_providers"], {"before": existing, "after": [*existing, "fixture"]})
        service = self.server.onboarding
        with patch.object(service, "_discover", wraps=service._discover) as discover:
            code, result, _ = self.request(
                "POST", panel.COMPLETE, {"plan": request, "digest": plan["digest"], "approved": True},
            )
        self.assertEqual(code, 200, result)
        self.assertEqual([c.args[0] for c in discover.call_args_list], ["fixture"])
        self.assertEqual(self.engine.require_project(path).allowed_providers, [*existing, "fixture"])

    def test_panel_explicit_refresh_probes_sibling_seats_and_gets_stay_passive(self):
        profiles = ("codex", "codex-sibling")
        for profile in profiles:
            self.engine.registry.register(
                FakeAdapter(profile), profile=AgentProfile(profile, "codex", "openai", auth_profile=profile),
            )
        project = self.engine.init_project(self.projects / "first-site", allowed_providers=[profiles[0]])
        now = datetime.now(timezone.utc)
        readings = [
            QuotaSnapshot(
                profile, Availability.AVAILABLE if index == 0 else Availability.EXHAUSTED,
                source="codex_app_server:account/rateLimits/read", account_scope="codex:fixture",
                auth_profile=profile, seat_scope=f"{index:064x}", quota_pool=f"openai:{profile}",
                confidence="high", observed_at=(now - timedelta(seconds=360 * index)).isoformat(),
                windows=(QuotaWindow("5h", remaining_pct=80 if index == 0 else 0,
                                     reset_at=(now + timedelta(hours=index + 1)).isoformat()),),
            )
            for index, profile in enumerate(profiles)
        ]
        selected, stale = readings
        for reading in readings:
            self.engine.store.save_quota_snapshot(reading)
        good_sibling = replace(stale, observed_at=selected.observed_at)
        path = f"/api/agents/status?project_id={project.project_id}"
        request = {"providers": [selected.provider], "project_id": project.project_id}
        self.enterContext(patch("oksoko.web.find_executable_on_path", return_value=None))
        self.enterContext(patch("oksoko.onboarding.discover_optional_providers", return_value={"providers": {}}))

        def card():
            status, result, _ = self.request("GET", path)
            self.assertEqual(status, 200, result)
            return next(item for item in result["agents"] if item["id"] == selected.provider)

        status, result, _ = self.request("POST", panel.VERIFY, request)
        self.assertEqual(status, 200, result)
        self.assertTrue(result["providers"][0]["admitted"])
        for endpoint, body in (
            (panel.VERIFY, {**request, "refresh_quota": True}),
            ("/api/quota", {"project_id": project.project_id}),
        ):
            with self.subTest(endpoint=endpoint):
                self.engine.store.save_quota_snapshot(stale)
                with patch.object(
                    self.engine.registry, "safe_probe_quota",
                    side_effect={selected.provider: selected,
                                 stale.provider: replace(good_sibling, seat_scope="wrong-seat")}.__getitem__,
                ) as probe:
                    self.assertFalse(card()["routable"])
                    probe.assert_not_called()
                    status, result, _ = self.request("POST", endpoint, body)
                    self.assertEqual(status, 200, result)
                    self.assertEqual(probe.call_args_list, [call(selected.provider), call(stale.provider)])
                    self.assertEqual(self.engine.store.get_quota_snapshot(stale.provider), stale)
                with patch.object(
                    self.engine.registry, "safe_probe_quota",
                    side_effect={selected.provider: selected, stale.provider: good_sibling}.__getitem__,
                ) as probe:
                    status, result, _ = self.request("POST", endpoint, body)
                    self.assertEqual(status, 200, result)
                    self.assertEqual(probe.call_args_list, [call(selected.provider), call(stale.provider)])
                    self.assertEqual(self.engine.store.get_quota_snapshot(stale.provider), good_sibling)
                    probe.reset_mock()
                    self.assertTrue(card()["routable"])
                    probe.assert_not_called()
