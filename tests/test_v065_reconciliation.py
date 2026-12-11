"""Regressions for the v0.6.5 compatibility decisions."""

import io
import json
import sqlite3
from contextlib import closing, redirect_stderr, redirect_stdout
from dataclasses import replace
from unittest.mock import patch

from oksoko.cli import main
from oksoko.config import GlobalConfig, load_global_config, save_global_config
from oksoko.models import ErrorKind, Mode, Role, TaskStatus
from oksoko.panel_i18n import translate
from oksoko.web import PanelServer, _present_error_detail

if __package__:
    from . import test_v057_runtime_settings_api as runtime
else:
    import test_v057_runtime_settings_api as runtime


class ReconciliationTests(runtime.LocalStateCase):
    request = runtime.RuntimeSettingsAndToggleApiTests.request

    def setUp(self):
        super().setUp()
        self.paths = self.engine.paths
        self.server = self.run_server(PanelServer)

    def test_runtime_settings_reload_external_edits_before_and_after_saving(self):
        save_global_config(self.paths, replace(load_global_config(self.paths), max_retries=5))
        with patch.object(self.engine, "refresh_config", wraps=self.engine.refresh_config) as refresh:
            payload, _ = self.request("GET", runtime.RUNTIME_API)
            self.assertEqual(payload["max_retries"], 5)
            payload, _ = self.request("POST", runtime.RUNTIME_API, body={"default_timeout_seconds": 90})
            self.assertEqual(payload["default_timeout_seconds"], 90)
            self.assertEqual(payload["max_retries"], 5)
            self.assertEqual(refresh.call_count, 2)
        self.assertIs(self.engine.config, self.engine.router.config)
        self.assertEqual(self.engine.config, load_global_config(self.paths))

    def test_guardian_localizes_blocked_finding_and_admission_detail(self):
        root = self.root / "project"
        root.mkdir()
        project = self.engine.init_project(root, allowed_providers=[self.worker.name])
        self.engine.update_project_config(root, guardian_enabled=True)
        session = self.engine.store.create_director_session(project.project_id, self.worker.name, Mode.SOLO)
        task, _ = self.engine.store.create_task(
            project_id=project.project_id, session_id=session.session_id, director_provider=self.worker.name,
            assigned_provider=self.worker.name, role=Role.DIRECTOR, mode=Mode.SOLO,
            description="Fixture", working_dir=str(root), permission_scope=session.permission_scope,
        )
        self.engine.store.transition_task(
            task.task_id, TaskStatus.BLOCKED, error_kind=ErrorKind.PROCESS_ERROR,
            error_message="process_error (phase=billing, reason=billing_denied)",
            expected_session_id=session.session_id, expected_fencing_token=session.fencing_token,
        )
        self.engine.store.release_session(session.session_id)
        for lang in ("en", "tr"):
            with self.subTest(lang=lang):
                report, _ = self.request("GET", f"/api/projects/{project.project_id}/guardian",
                                         headers={"Accept-Language": lang})
                finding, = [item for item in report["findings"] if item.get("task_id") == task.task_id]
                self.assertEqual(finding["kind"], "blocked")
                self.assertEqual(finding["message"], translate(lang, "guardian.finding.blocked"))
                self.assertEqual(finding["error_detail"], translate(lang, "error.admission_billing_denied"))

    def test_quota_admission_detail_keeps_provider_and_threshold_in_both_languages(self):
        detail = "Provider 'fixture' unavailable: Usable capacity 10.5% is below hard quota threshold 20%"
        self.assertEqual(_present_error_detail("en", detail), detail)
        self.assertEqual(
            _present_error_detail("tr", detail),
            "'fixture' için kullanılabilir kota %10.5, sert kota eşiği %20.",
        )

    def test_only_json_run_writes_a_failure_document(self):
        for args, method in ((["run", "Fixture"], "run_managed_task"), (["status"], "get_status")):
            with self.subTest(command=args[0]):
                stdout, stderr = io.StringIO(), io.StringIO()
                with (
                    patch.object(self.engine, method, side_effect=ValueError("PASSWORD=fixture-secret")),
                    redirect_stdout(stdout), redirect_stderr(stderr),
                ):
                    self.assertEqual(main(["--json", "--project", str(self.root), *args], engine=self.engine), 1)
                self.assertEqual(stderr.getvalue(), "oksoko error: PASSWORD=[REDACTED]\n")
                if args[0] == "run":
                    self.assertEqual(json.loads(stdout.getvalue()), {"status": "failed", "error": "PASSWORD=[REDACTED]"})
                else:
                    self.assertEqual(stdout.getvalue(), "")

    def test_route_explain_reads_committed_live_wal_without_writing(self):
        root = self.root / "project"
        root.mkdir()
        db = self.paths.db_file
        wal = db.with_name(db.name + "-wal")
        with closing(sqlite3.connect(db)) as held:
            held.execute("SELECT COUNT(*) FROM projects").fetchone()
            project = self.engine.init_project(root, allowed_providers=[self.worker.name])
            before = db.read_bytes(), wal.read_bytes()
            output = io.StringIO()
            with patch("oksoko.cli.resolve_paths", return_value=self.paths), redirect_stdout(output):
                self.assertEqual(main(["--project", str(root), "--json", "route", "explain"]), 0)
            self.assertEqual(json.loads(output.getvalue())["project_id"], project.project_id)
            self.assertEqual((db.read_bytes(), wal.read_bytes()), before)

    def test_invalid_config_names_typo_and_recommends_restart(self):
        token = "ghp_" + "A" * 36
        with self.assertRaisesRegex(ValueError, r"auto_faillover.*Restart this process") as failure:
            GlobalConfig.from_dict({"auto_faillover": True, token: "fixture"})
        self.assertNotIn(token, str(failure.exception))

    def test_json_run_parser_error_preserves_stderr(self):
        stdout, stderr = io.StringIO(), io.StringIO()
        with redirect_stdout(stdout), redirect_stderr(stderr), self.assertRaises(SystemExit) as exit:
            main(["--json", "run"], engine=self.engine)
        self.assertEqual(exit.exception.code, 2)
        self.assertIn("oksoko run: error:", stderr.getvalue())
        self.assertEqual(json.loads(stdout.getvalue()), {
            "status": "failed", "error": "the following arguments are required: prompt",
        })
