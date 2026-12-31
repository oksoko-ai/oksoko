"""Offline parity, read-only state access, and release packaging checks."""

import io
import json
import os
import re
import runpy
import sqlite3
import tarfile
import tempfile
import tomllib
import unittest
from contextlib import redirect_stderr, redirect_stdout
from importlib import resources
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from oksoko.adapter_kit import AdapterContractChecks
from oksoko.adapters.fake import FakeAdapter, FakeScriptStep
from oksoko.adapters.registry import AdapterRegistry
from oksoko.cli import main as cli_main
from oksoko.config import resolve_paths
from oksoko.conversation import ConversationService
from oksoko.core import OksokoEngine, PolicyViolationError
from oksoko.models import Availability, QuotaSnapshot, QuotaWindow, TaskStatus, WorkspaceType
from oksoko.panel_i18n import english_job
from oksoko.tui import render_tui_snapshot
from oksoko.work import WorkService


ROOT = Path(__file__).resolve().parents[1]


class TerminalViewerTests(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.project = root / "project"
        self.project.mkdir()
        self.home = root / "state"
        self.enterContext(patch.dict(os.environ, {
            "OKSOKO_HOME": str(self.home), "OKSOKO_MANAGED": "", "OKSOKO_MANAGED_ROLE": "",
            "OKSOKO_WEB_PROJECT_ROOT": str(root),
        }))
        self.paths = resolve_paths()
        self.engine = self.open_engine()
        self.project_id = self.engine.init_project(
            self.project, allowed_providers=["fixture"], workspace_type=WorkspaceType.GENERAL_CHAT,
        ).project_id
        self.conversations = ConversationService(self.engine)
        self.history = self.paths.data_dir / "conversations" / "history.db"

    def open_engine(self):
        return OksokoEngine(
            paths=self.paths,
            registry=AdapterRegistry([FakeAdapter("fixture", script=[FakeScriptStep(stdout="Stored task result")])]),
        )

    def cli(self, *args, engine=None, expected=0):
        stdout, stderr = io.StringIO(), io.StringIO()
        with redirect_stdout(stdout), redirect_stderr(stderr):
            code = cli_main(["--project", str(self.project), *args], engine=engine)
        self.assertEqual(code, expected, stderr.getvalue())
        return stdout.getvalue(), stderr.getvalue()

    def state_files(self):
        return {
            path.relative_to(self.home): (path.stat().st_mtime_ns, path.read_bytes())
            for path in self.home.rglob("*") if path.is_file()
        }

    def submit_job(self, work, request_id):
        return work.submit(None, {
            "text": "Review a fixture", "mode": "analysis", "request_id": request_id, "workspace_id": self.project_id,
        })

    def test_snapshots_agree_with_cli_and_services_after_reopen_without_writes(self):
        task = self.engine.run_managed_task(
            project_path=self.project, prompt="SOLO: Inspect fixture", director_provider="fixture",
        ).task
        self.assertEqual(task.status, TaskStatus.SUCCEEDED)
        self.assertEqual(task.result_summary, "Stored task result")
        self.engine.set_quota_snapshot(QuotaSnapshot(
            provider="fixture", availability=Availability.AVAILABLE, confidence="high",
            windows=(QuotaWindow("5h", remaining_pct=65),),
        ))
        work = WorkService(self.conversations, start=False)
        self.addCleanup(work.close)
        finished = self.submit_job(work, "finished")["id"]
        claimed = work._claim()
        self.assertEqual(claimed["id"], finished)
        work.progress(finished, "author", "succeeded", provider="fixture")
        with patch("oksoko.work.WorkExecution.run", return_value=("Stored job result", [])):
            work._run(claimed)
        queued = self.submit_job(work, "queued")["id"]
        foreign = work.submit(None, {
            "text": "Foreign owner fixture", "mode": "analysis", "request_id": "foreign", "folder": self.project.name,
        }, owner_scope="other-owner", owner_project_id=self.project_id)["id"]
        unbound = work.submit(None, {"text": "Unbound fixture", "mode": "analysis", "request_id": "unbound"})["id"]

        reopened = self.open_engine()
        expected_status = json.loads(self.cli("--json", "status", engine=reopened)[0])
        reopened_work = WorkService(ConversationService(reopened), start=False)
        self.addCleanup(reopened_work.close)
        expected_jobs = json.loads(self.cli("--json", "work", "list", engine=reopened)[0])["jobs"]
        local_jobs = reopened_work.list(project_id=self.project_id, exact_project=True, local_only=True)
        self.assertEqual(expected_jobs, [english_job(job) for job in local_jobs])
        self.assertEqual([(item["id"], item["status"], item["result"]) for item in expected_jobs], [
            (queued, "queued", None), (finished, "succeeded", "Stored job result"),
        ])
        cli_job = json.loads(self.cli("--json", "work", "status", finished, engine=reopened)[0])
        selected = english_job(reopened_work.get(finished, project_id=self.project_id, require_binding=True))
        self.assertEqual({key: cli_job[key] for key in selected}, selected)
        for job_id in (foreign, unbound):
            stdout, stderr = self.cli("--json", "work", "status", job_id, engine=reopened, expected=1)
            self.assertEqual(stdout, "")
            self.assertIn("Job not found", stderr)
        before = self.state_files()

        connect = sqlite3.connect

        def read_only_connect(database, *args, **kwargs):
            self.assertTrue(kwargs.get("uri"))
            self.assertIn("?mode=ro", database)
            return connect(database, *args, **kwargs)

        with (
            patch("sqlite3.connect", side_effect=read_only_connect),
            patch.object(AdapterRegistry, "safe_probe_quota", side_effect=AssertionError("quota probe")),
            patch.object(WorkService, "_serve", side_effect=AssertionError("scheduler started")),
        ):
            output = self.cli("tui", "--once", "--job", finished)[0]
            snapshot = json.loads(self.cli("tui", "--once", "--job", finished, "--json")[0])
            detail = json.loads(self.cli("--json", "tui", "--task", task.task_id)[0])["selected_task"]
            self.assertEqual(self.cli("tui", "--job", finished)[0], output)
            for job_id in (foreign, unbound):
                stdout, stderr = self.cli("tui", "--once", "--json", "--job", job_id, expected=1)
                self.assertEqual(stdout, "")
                self.assertIn("Workflow job not found", stderr)
                self.assertNotIn(job_id, output)
                self.assertNotIn(job_id, json.dumps(snapshot))

        self.assertEqual(snapshot["project"], expected_status["project"])
        self.assertEqual(snapshot["lease"], expected_status["lease"])
        self.assertEqual(snapshot["jobs"], expected_jobs)
        self.assertEqual(snapshot["selected_job"], selected)
        for actual, expected in zip(snapshot["tasks"], expected_status["tasks"], strict=True):
            del expected["description"]
            self.assertEqual({key: actual[key] for key in expected}, expected)
        self.assertEqual(detail["result"], reopened.store.get_task(task.task_id).result_summary)
        self.assertEqual(snapshot["tasks"][0]["result"], detail["result"])
        pool = snapshot["quota_pools"]["fixture:default"]
        self.assertEqual((pool["members"], pool["bottleneck_remaining_pct"]), (["fixture"], 65))
        for entry in (f"{queued} [queued]", f"{finished} [succeeded]", f"{task.task_id} [succeeded]",
                      "provider=fixture", "Stored job result", "Quota pools"):
            self.assertIn(entry, output)
        self.assertNotIn("\x1b", output)
        self.assertEqual(self.state_files(), before)

    def test_fresh_history_and_missing_state_are_never_created_by_the_viewer(self):
        before = self.state_files()
        snapshot = json.loads(self.cli("tui", "--once", "--json")[0])
        self.assertEqual(snapshot["jobs"], [])
        self.assertFalse(self.history.parent.exists())
        self.assertEqual(self.state_files(), before)
        absent = self.home.parent / "absent"
        with patch.dict(os.environ, {"OKSOKO_HOME": str(absent)}):
            self.assertIn("Run `oksoko init` first", self.cli("tui", "--once", expected=1)[1])
        self.assertFalse(absent.exists())

    def test_refuses_managed_workers_before_reading(self):
        with patch.dict(os.environ, {"OKSOKO_MANAGED_ROLE": "worker"}):
            output, error = self.cli("tui", "--once", expected=1)
            self.assertEqual(output, "")
            self.assertIn("Managed workers cannot invoke Oksoko control operations", error)
        with patch.object(self.engine.store, "is_pid_in_active_worker_tree", return_value=True):
            with self.assertRaises(PolicyViolationError):
                render_tui_snapshot(self.engine, self.project)
        self.assertFalse(self.history.exists())

    def test_legacy_rows_are_read_without_migration_and_redacted(self):
        work = WorkService(self.conversations, start=False)
        self.addCleanup(work.close)
        job_id = self.submit_job(work, "legacy")["id"]
        token = "ghp_" + "a" * 36
        with self.conversations._database() as connection:
            connection.execute(
                "UPDATE panel_work SET result = ? WHERE id = ?", (f"Result {token}\x1b[2J", job_id),
            )
            connection.execute("ALTER TABLE panel_work DROP COLUMN folder")
            connection.execute("ALTER TABLE panel_work_metrics DROP COLUMN model")
            connection.execute("ALTER TABLE panel_work_metrics DROP COLUMN effort")
        before = self.state_files()
        text = self.cli("tui", "--once", "--job", job_id)[0]
        machine = self.cli("tui", "--json", "--job", job_id)[0]
        for output in (text, machine):
            self.assertIn("[REDACTED_GH_TOKEN]", output)
            self.assertNotIn(token, output)
            self.assertNotIn("\x1b", output)
        self.assertIsNone(json.loads(machine)["selected_job"]["folder"])
        self.assertEqual(self.state_files(), before)

    def test_history_without_owner_information_is_hidden_without_migration(self):
        work = WorkService(self.conversations, start=False)
        self.addCleanup(work.close)
        job_id = self.submit_job(work, "missing-owner")["id"]
        with self.conversations._database() as connection:
            connection.execute("ALTER TABLE panel_work DROP COLUMN owner_scope")
        before = self.state_files()
        self.assertEqual(json.loads(self.cli("tui", "--once", "--json")[0])["jobs"], [])
        stdout, stderr = self.cli("tui", "--once", "--job", job_id, expected=1)
        self.assertEqual(stdout, "")
        self.assertIn("Workflow job not found", stderr)
        self.assertEqual(self.state_files(), before)

    def test_terminal_retries_busy_state_then_refreshes_and_exits_on_interrupt(self):
        writer = sqlite3.connect(self.paths.db_file)
        self.addCleanup(writer.close)
        writer.execute("BEGIN IMMEDIATE")
        self.assertIn("requires checkpointed Oksoko state", self.cli("tui", "--once", expected=1)[1])
        stdout = io.StringIO()

        def wait(_):
            if "Recent jobs" in stdout.getvalue():
                raise KeyboardInterrupt
            writer.close()

        sleep = Mock(side_effect=wait)
        with (
            redirect_stdout(stdout),
            patch("sys.stdin.isatty", return_value=True),
            patch.object(stdout, "isatty", return_value=True),
            patch("oksoko.tui.time", SimpleNamespace(sleep=sleep)),
        ):
            self.assertEqual(cli_main(["--project", str(self.project), "tui"]), 0)
        self.assertEqual(sleep.call_count, 2)
        self.assertEqual(stdout.getvalue().count("\x1b[2J\x1b[H"), 2)
        self.assertIn("requires checkpointed Oksoko state", stdout.getvalue())


class PackagingTests(unittest.TestCase):
    def test_release_checklist_links_point_to_existing_test_files(self):
        checklist = ROOT / "docs" / "RELEASE_V1_CHECKLIST.md"
        ledger = checklist.read_text(encoding="utf-8")
        paths = set(re.findall(r"\btests/[\w./-]+\.py\b", ledger))
        self.assertIn("tests/test_v04_tui_and_packaging.py", paths)
        self.assertIn("tests/test_v04_observability.py", paths)
        for path in sorted(paths):
            with self.subTest(path=path):
                self.assertTrue((ROOT / path).is_file())

    def test_declared_symbol_is_available_and_adapter_kit_imports(self):
        symbol = "assets/oksoko-symbol-transparent.png"
        with (ROOT / "pyproject.toml").open("rb") as handle:
            metadata = tomllib.load(handle)
        self.assertIn(symbol, metadata["tool"]["setuptools"]["package-data"]["oksoko"])
        self.assertTrue(resources.files("oksoko").joinpath(symbol).read_bytes().startswith(b"\x89PNG\r\n\x1a\n"))
        self.assertEqual(AdapterContractChecks.__module__, "oksoko.adapter_kit")

    def test_export_excludes_internal_reports_and_handover_files(self):
        internal = (
            "RC11_STABILIZATION_REPORT.md", "V0.1_AUDIT.md", "audits/private.md",
            "devam.md", "docs/DEVAM.md", "devam.oksoko-checkpoint.md", "project/devam.oksoko-checkpoint.md",
        )
        public = ("docs/RELEASE_V1_CHECKLIST.md", "tests/test_memory_devam.py")
        archive = io.BytesIO()
        with tarfile.open(fileobj=archive, mode="w") as tar:
            for name in (*internal, *public):
                tar.addfile(tarfile.TarInfo(name))
        exporter = runpy.run_path(str(ROOT / "scripts" / "export_public_tree.py"))["main"]
        with tempfile.TemporaryDirectory() as root:
            out = Path(root) / "public"
            with (
                patch.dict(exporter.__globals__, {"_run": lambda args, cwd: (
                    str(ROOT).encode() if args[1] == "rev-parse" else archive.getvalue()
                )}),
                redirect_stdout(io.StringIO()),
            ):
                self.assertEqual(exporter([
                    "--out", str(out), "--author", "Release Fixture <fixture@example.invalid>", "--scan-only",
                ]), 0)
            self.assertEqual({path.relative_to(out).as_posix() for path in out.rglob("*") if path.is_file()},
                             set(public))
