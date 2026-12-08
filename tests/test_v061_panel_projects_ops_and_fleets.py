"""Deterministic HTTP coverage for project operations, fleets, and guarded apply."""

from __future__ import annotations

import json
import os
import re
import subprocess
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

if __package__:
    from . import test_v057_auth_flow_and_api as fixture
    from .test_v058_offline_demo import snapshot
else:
    import test_v057_auth_flow_and_api as fixture
    from test_v058_offline_demo import snapshot

from oksoko.adapters.fake import FakeScriptStep
from oksoko.core import PolicyViolationError
from oksoko.demo import DEMO_STREAM
from oksoko.models import Mode, Role, TaskPriority, TaskStatus, WorkspaceType
from oksoko.web import SESSION_COOKIE, PanelServer

STATIC = Path(__file__).resolve().parents[1] / "src/oksoko/ui/static/js"


class PanelProjectOperationsTests(fixture.LocalStateCase):
    def setUp(self):
        super().setUp()
        self.workspace = self.root / "workspace"
        self.workspace.mkdir()
        self.project_root = self.workspace / "primary"
        self.project_root.mkdir()
        self.other_root = self.workspace / "other"
        self.other_root.mkdir()
        self.enterContext(patch.dict(os.environ, {"OKSOKO_WEB_PROJECT_ROOT": str(self.workspace)}))
        self.server = self.run_server(PanelServer, remote_origin=fixture.REMOTE)

    def register(self):
        self.project = self.engine.init_project(self.project_root, allowed_providers=["fixture"])
        self.other = self.engine.init_project(self.other_root, allowed_providers=["fixture"])
        self.endpoint = "/api/projects/" + self.project.project_id
        self.foreign = "/api/projects/" + self.other.project_id

    def request(self, method, path, expected=200, *, data=None, bearer=True, headers=None):
        outgoing = {} if method == "OPTIONS" else {"Origin": self.server.origin}
        if bearer:
            outgoing["Authorization"] = f"Bearer {self.server.token}"
        if data is not None:
            outgoing["Content-Type"] = "application/json"
        outgoing.update(headers or {})
        with closing(self.connection(*self.server.server_address, timeout=30)) as connection:
            connection.request(method, path, body=json.dumps(data) if data is not None else None, headers=outgoing)
            with connection.getresponse() as response:
                raw = response.read()
                self.assertEqual(response.status, expected, raw)
                if response.headers.get_content_type() == DEMO_STREAM:
                    return list(map(json.loads, raw.splitlines()))
                return json.loads(raw)

    def test_all_workspace_types_include_first_project_registration(self):
        setup = self.request("GET", "/api/setup/status")
        self.assertEqual(set(setup["workspace_types"]), {item.value for item in WorkspaceType})
        response = self.request("POST", "/api/setup/workspace", 201,
                                data={"folder": "primary", "workspace_type": "personal_assistant"})
        stored = self.engine.store.get_project(response["workspace"]["id"])
        self.assertEqual(stored.workspace_type, WorkspaceType.PERSONAL_ASSISTANT)
        [project] = self.request("GET", "/api/projects")["projects"]
        self.assertEqual(project["workspace_type"], "personal_assistant")

    def test_project_settings_and_pause_are_project_scoped(self):
        self.register()
        config_before = snapshot(self.engine.paths.config_dir)
        settings_path = self.endpoint + "/settings"
        settings = {
            "auto_failover": False, "auto_resume": True, "guardian_enabled": True,
            "max_parallel_workers": 3, "quota_reserves": {"fixture": 25},
        }
        self.assertEqual(self.request("POST", settings_path, data=settings)["settings"], settings)
        self.assertEqual(self.request("GET", self.endpoint)["settings"], settings)
        result = self.request("POST", settings_path, data={"quota_reserves": {"another": 0}})
        self.assertEqual(result["settings"]["quota_reserves"], {"fixture": 25, "another": 0})
        result = self.request("POST", settings_path, data={"max_parallel_workers": None})
        self.assertIsNone(result["settings"]["max_parallel_workers"])
        for data in ({}, {"auto_resume": 1}, {"guardian_enabled": "yes"}, {"max_parallel_workers": 9},
                     {"quota_reserves": {"fixture": True}}, {"allowed_providers": []}):
            with self.subTest(data=data):
                self.request("POST", settings_path, 400, data=data)
        paused = self.request("POST", self.endpoint + "/pause")["settings"]
        self.assertFalse(paused["auto_resume"])
        self.assertTrue(paused["guardian_enabled"])
        self.assertEqual(self.engine.store.get_project(self.other.project_id), self.other)
        self.assertEqual(snapshot(self.engine.paths.config_dir), config_before)
        events = self.engine.store.list_events(project_id=self.project.project_id, event_type="project.paused")
        self.assertEqual(len(events), 1)

    def test_route_guardian_and_handover_previews_do_not_dispatch_or_write(self):
        self.register()
        self.engine.set_quota_snapshot(self.quota(100))
        self.engine.update_project_config(self.project_root, guardian_enabled=True)
        (self.project_root / "pyproject.toml").write_text("[project]\n", encoding="utf-8")
        with patch.object(self.engine.store, "transaction", side_effect=AssertionError("unexpected write")), \
                patch.object(self.engine.registry, "safe_probe_quota", side_effect=AssertionError("unexpected probe")):
            explain = self.request("POST", self.endpoint + "/route-explain", data={"model": "fake-model"})
            self.assertEqual(explain["project_id"], self.project.project_id)
            self.assertTrue(explain["dry_run"])
            self.assertFalse(explain["probed"])
            self.assertEqual(explain["candidates"][0]["provider"], "fixture")
            self.assertEqual(self.request("GET", self.foreign + "/guardian")["status"], "disabled")
            guardian = self.request("GET", self.endpoint + "/guardian")
            self.assertIn("pyproject.toml", guardian["manifests"])
            handover = self.request("POST", self.endpoint + "/handover", data={"confirm": False})
            self.assertTrue(handover["dry_run"])
            self.assertIn("eligible_targets", handover)
        self.assertEqual(self.worker.calls, [])
        self.request("POST", self.endpoint + "/handover", 403,
                     data={"target_provider": "outside", "confirm": True})
        result = self.request("POST", self.endpoint + "/handover", data={"target_provider": "fixture", "confirm": True})
        self.assertEqual(result["to_provider"], "fixture")
        self.assertTrue(result["checkpoint_id"])

    def test_controlled_job_passes_all_optional_options_to_the_engine(self):
        self.register()
        self.worker.set_quota_snapshot(self.quota(100))
        self.engine.set_quota_snapshot(self.quota(100))
        data = {"project_id": self.project.project_id, "prompt": "Inspect the fixture", "provider": "fixture",
                "model": "fake-model", "effort": "low", "priority": "critical"}
        self.request("POST", "/api/jobs", 400, data={**data, "priority": "urgent"})
        self.request("POST", "/api/jobs", 400, data={**data, "model": "--invalid"})
        job = self.request("POST", "/api/jobs", 202, data=data)

        def completed():
            return next((task for task in self.engine.store.list_tasks(project_id=self.project.project_id)
                         if task.idempotency_key == job["id"] and task.status is TaskStatus.SUCCEEDED), None)

        task = self.wait_for(completed)
        self.assertEqual(task.priority, TaskPriority.CRITICAL)
        [call] = self.worker.calls
        self.assertEqual((task.assigned_provider, call.model, call.effort), ("fixture", "fake-model", "low"))

    def test_worker_reports_are_scoped_and_advisory(self):
        self.register()
        store = self.engine.store
        project = self.project.project_id
        director = store.create_director_session(project, "fixture", Mode.TEAM)
        worker = store.create_worker_session(project, director.session_id, director.fencing_token, "fixture",
                                             max_parallel_workers=4)
        task, _ = store.create_task(project_id=project, session_id=worker.session_id, director_provider="fixture",
                                    assigned_provider="fixture", role=Role.WORKER, mode=Mode.TEAM,
                                    description="Inspect", working_dir=str(self.project_root))
        store.transition_task(task.task_id, TaskStatus.RUNNING, expected_session_id=director.session_id,
                              expected_fencing_token=director.fencing_token)
        attempt = store.record_attempt_start(task.task_id, worker.session_id, "fixture", 1, None)
        report = store.record_worker_report(project, task.task_id, attempt, "done", "Ready for review")
        suffix = f"/tasks/{task.task_id}/reports"
        with patch.object(store, "transaction", side_effect=AssertionError("unexpected write")):
            [actual] = self.request("GET", self.endpoint + suffix)["reports"]
            self.assertEqual(actual, report)
            self.assertTrue(actual["advisory_only"])
            self.request("GET", self.foreign + suffix, 404)
        self.assertEqual(store.get_task(task.task_id).status, TaskStatus.RUNNING)

    def test_rerun_requires_risk_acknowledgements_and_uses_selected_checkpoint(self):
        self.register()
        self.worker.set_quota_snapshot(self.quota(100))
        original = self.engine.run_managed_task(project_path=self.project_root, prompt="Inspect the fixture",
                                                has_external_side_effects=True, idempotent=False)
        suffix = f"/tasks/{original.task.task_id}/rerun"
        data = {"from_checkpoint": original.checkpoint_id}
        with patch.object(self.engine.store, "transaction", side_effect=AssertionError("unexpected write")):
            plan = self.request("POST", self.endpoint + suffix, data={**data, "confirm": False})
            self.assertTrue(plan["dry_run"])
            self.assertEqual(plan["from_checkpoint"], original.checkpoint_id)
            self.assertEqual(set(plan["replay_risks"]), {"has_external_side_effects", "non_idempotent"})
            self.request("POST", self.endpoint + suffix, 403, data={**data, "confirm": True})
            self.request("POST", self.foreign + suffix, 404, data=data)
        result = self.request("POST", self.endpoint + suffix, data={
            **data, "confirm": True, "ack_replay_risk": plan["replay_risks"],
        })
        rerun = self.engine.store.get_task(result["task"]["id"])
        self.assertNotEqual(rerun.task_id, original.task.task_id)
        [link] = self.engine.store.list_events(task_id=rerun.task_id, event_type="task.rerun_of")
        self.assertEqual(link["payload"]["checkpoint_id"], original.checkpoint_id)
        self.assertEqual(len(self.worker.calls), 2)

    def test_artifact_registration_refuses_escape_and_removal_preserves_file(self):
        self.register()
        endpoint = self.endpoint + "/artifacts"
        file = self.project_root / "report.txt"
        file.write_text("Offline report\n", encoding="utf-8")
        self.assertEqual(self.request("GET", endpoint)["artifacts"], [])
        self.request("POST", endpoint, 400, data={"path": "../outside"})
        artifact = self.request("POST", endpoint, data={"path": file.name})["artifact"]
        self.assertRegex(artifact["sha256"], r"^[a-f0-9]{64}$")
        self.assertEqual(self.request("GET", endpoint)["artifacts"], [artifact])
        suffix = "/artifacts/" + artifact["artifact_id"]
        self.request("DELETE", self.foreign + suffix, 404)
        self.assertTrue(self.request("DELETE", self.endpoint + suffix)["removed"])
        self.assertEqual(self.request("GET", endpoint)["artifacts"], [])
        self.assertEqual(file.read_text(encoding="utf-8"), "Offline report\n")

    def test_fleet_save_preview_compare_and_remove(self):
        self.register()
        git_env = {key: val for key, val in os.environ.items() if not key.startswith("GIT_")}
        git_env.update(GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1", GIT_TERMINAL_PROMPT="0")

        def git(*args):
            return subprocess.run(
                ["git", "-c", "user.name=Fixture", "-c", "user.email=fixture@example.org",
                 "-c", "core.hooksPath=" + os.devnull, *args],
                cwd=self.project_root, env=git_env, shell=False, capture_output=True, text=True, check=True,
            ).stdout.strip()

        git("init", "--initial-branch=main")
        file = self.project_root / "solution.txt"
        file.write_text("original\n", encoding="utf-8")
        git("add", file.name)
        git("commit", "--no-gpg-sign", "-m", "Shared base")
        base = git("rev-parse", "HEAD")
        self.worker.set_quota_snapshot(self.quota(100))
        self.engine.set_quota_snapshot(self.quota(100))
        members = ["fixture@fake-model:low", "fixture@fake-model:high"]
        endpoint = "/api/fleets"
        self.request("POST", endpoint, 400, data={"name": "review", "members": ["bad@", "fixture"]})
        self.request("POST", endpoint, data={"name": "review", "members": members})
        self.assertEqual(self.request("GET", endpoint)["fleets"], {"review": members})
        with patch.object(self.engine.store, "transaction", side_effect=AssertionError("unexpected write")):
            preview = self.request("POST", endpoint + "/review/preview", data={"project_id": self.project.project_id})
            self.assertTrue(preview["eligible"])
            self.assertEqual([member["spec"] for member in preview["members"]], members)
            self.assertTrue(all(member["quota_source"] == "cached" for member in preview["members"]))
        self.assertEqual(self.worker.calls, [])
        self.worker.enqueue(FakeScriptStep(write_file=(file.name, "first\n")))
        self.worker.enqueue(FakeScriptStep(write_file=(file.name, "second\n")))
        compare = self.endpoint + "/deliverables/compare"
        self.request("POST", compare, 400, data={"prompt": "Compare", "fleet": "review", "candidates": members})
        result = self.request("POST", compare, data={"prompt": "Compare", "fleet": "review"})
        self.assertTrue(result["approval_required"])
        self.assertEqual(result["base_commit"], base)
        self.assertEqual([candidate["status"] for candidate in result["candidates"]], ["succeeded", "succeeded"])
        self.assertEqual(len({candidate["manifest_sha256"] for candidate in result["candidates"]}), 2)
        self.assertEqual(len({call.working_dir for call in self.worker.calls}), 2)
        self.assertEqual(file.read_text(encoding="utf-8"), "original\n")
        self.assertEqual(git("status", "--porcelain"), "")
        self.assertTrue(self.request("DELETE", endpoint + "/review")["removed"])
        self.assertEqual(self.request("GET", endpoint)["fleets"], {})

    def test_demo_apply_is_disposable_in_json_and_stream(self):
        before = snapshot(self.root / "state")
        path = "/api/demo/try"
        preview = self.request("POST", path)
        self.assertEqual(preview["deliverable"]["status"], "awaiting_approval")
        applied = self.request("POST", path, data={"apply": True})
        self.assertEqual(applied["deliverable"]["status"], "applied")
        *events, result = self.request("POST", path, data={"apply": True}, headers={"Accept": DEMO_STREAM})
        self.assertEqual(events[-1]["stage"], "applied")
        self.assertTrue(result["simulated"])
        self.assertEqual(result["deliverable"]["patch"], preview["deliverable"]["patch"])
        self.assertEqual(snapshot(self.root / "state"), before)

    def test_all_mutations_require_control_origin_auth_csrf_and_writable_state(self):
        self.register()
        session, csrf = self.server.sessions.issue(self.server.origin)
        cookie = {"Cookie": f"{SESSION_COOKIE}={session}"}
        # Unsupported methods retain the handler's method error.
        self.request("OPTIONS", "/api/jobs", 501)
        source = self.engine.run_managed_task(
            project_path=self.project_root, prompt="Inspect the fixture", idempotent=True, timeout_seconds=10,
        )
        mutations = (
            ("POST", self.endpoint + "/settings", {"auto_resume": True}),
            ("POST", self.endpoint + "/pause", {}),
            ("POST", self.endpoint + "/handover", {"target_provider": "fixture", "confirm": True}),
            ("POST", self.endpoint + f"/tasks/{source.task.task_id}/rerun", {"confirm": True}),
            ("POST", self.endpoint + "/artifacts", {"path": "file.txt"}),
            ("DELETE", self.endpoint + "/artifacts/abc", None),
            ("POST", "/api/fleets", {"name": "example", "members": ["fixture"]}),
            ("DELETE", "/api/fleets/example", None),
            ("POST", self.endpoint + "/deliverables/compare", {"prompt": "Compare", "fleet": "example"}),
            ("POST", "/api/jobs", {"project_id": self.project.project_id, "prompt": "Check"}),
            ("POST", "/api/demo/try", {"apply": True}),
            ("POST", "/api/update/apply", {"version": "99.0.1", "confirm": True}),
        )
        for method, path, data in mutations:
            with self.subTest(path=path):
                self.request(method, path, 401, data=data, bearer=False)
                self.request(method, path, 403, data=data, headers={"Origin": fixture.REMOTE})
                self.request(method, path, 403, data=data, bearer=False, headers=cookie)
                with patch.object(self.engine.store, "_read_only", True):
                    self.request(method, path, 403, data=data, bearer=False,
                                 headers={**cookie, "X-Oksoko-CSRF": csrf})
                with patch.object(self.engine, "require_control_context", side_effect=PolicyViolationError("worker")):
                    self.request(method, path, 403, data=data)

    def test_update_apply_reuses_installer_with_confirmation_and_supported_status(self):
        endpoint = "/api/update/apply"
        data = {"version": "99.0.1", "confirm": True}
        with patch("oksoko.update_install.supports_apply", return_value=False) as supported, \
                patch("oksoko.update_install._install_release", return_value={"status": "applied", "version": "99.0.1"}) as install:
            self.request("GET", endpoint, 405)
            self.request("POST", endpoint, 400, data={**data, "confirm": False})
            self.request("POST", endpoint, 400, data={**data, "version": "unstable"})
            self.request("POST", endpoint, 409, data=data)
            install.assert_not_called()
            supported.return_value = True
            self.request("POST", endpoint, 409, data={**data, "version": "0.0.1"})
            install.assert_not_called()
            result = self.request("POST", endpoint, data=data)
            self.assertEqual(result, {"status": "applied", "version": "99.0.1"})
            install.assert_called_once_with("99.0.1")

    def test_ui_operation_wiring_and_bilingual_copy(self):
        projects = (STATIC / "views/projects.js").read_text(encoding="utf-8")
        settings = (STATIC / "views/settings.js").read_text(encoding="utf-8")
        demo = (STATIC / "components/setup-modal.js").read_text(encoding="utf-8")
        api = (STATIC / "api.js").read_text(encoding="utf-8")
        copy = (STATIC / "i18n.js").read_text(encoding="utf-8")
        for workspace in WorkspaceType:
            self.assertIn(f'"{workspace.value}"', projects)
        for operation in ("/api/jobs", "/settings", "/pause", "/route-explain", "/guardian", "/reports",
                          "/rerun", "ack_replay_risk", "from_checkpoint", "/handover", "/artifacts",
                          "/api/fleets", "/deliverables/compare"):
            self.assertIn(f'"{operation}"' if operation.startswith("/") else operation, projects)
        for token in ("apply_supported", "/api/update/apply", "confirm: true", "showDialog"):
            self.assertIn(token, settings)
        self.assertIn("simulate(true)", demo)
        self.assertIn("{apply: true}", api)
        for key in [*(item.value for item in WorkspaceType), "projectSettings", "pauseProject", "routeExplain",
                    "guardian", "workerReports", "rerunTask", "manualHandover", "artifacts", "fleets",
                    "comparePatches", "applyUpdate", "confirmUpdate", "confirmDemoApply", "demo_applied"]:
            self.assertRegex(copy, rf'(?m)^  {re.escape(key)}: \["[^"]+",\s*"[^"]+"\]')
        self.assertNotIn("innerHTML", projects + settings + demo + api)
