"""Offline regressions for the v0.6.5 panel audit."""

import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from oksoko.adapters.grok import GrokAccess, GrokAdapter, RunRequest
from oksoko.config import GlobalConfig
from oksoko.models import PermissionScope
from oksoko.provider_install import ProviderInstaller
from oksoko.runner import ProcessResult
from oksoko.work_folders import WorkFolders
from tests import test_v065_r3_panel as panel_http
from tests import test_v066_panel_ui as panel_ui


class GrokScopeTests(unittest.TestCase):
    def test_chat_only_never_launches_with_native_global_context(self):
        probe = Mock(return_value=GrokAccess(True, "subscription", False, "fixture", "1.0.106"))
        adapter = GrokAdapter(access_probe=probe)
        runner = Mock()
        runner.run.return_value = ProcessResult(0, "", "", False, False, 0, 1)
        request = RunRequest("Discuss", Path("/fixture/project"), permission_scope=PermissionScope.CHAT_ONLY)
        with patch.object(adapter, "_find_binary", return_value="/fixture/grok"):
            result = adapter.execute(request, runner)
            with self.assertRaisesRegex(ValueError, "another agent"):
                adapter.build_command(request)
        self.assertTrue(result.raw_metadata["admission_denied"])
        self.assertEqual(result.raw_metadata["prelaunch_reason"], "isolation_required")
        probe.assert_not_called()
        runner.run.assert_not_called()


class PanelRoutingTests(unittest.TestCase):
    def test_reactive_routing_accepts_unknown_and_stale_telemetry(self):
        panel = panel_http.PanelHandlerTests()
        panel.setUp()
        quotas = panel.server.jobs.quota_state.return_value
        panel.server.jobs.engine.registration_binding.return_value = object()
        quotas["expert"]["hard_quota_threshold_pct"] = None
        quota = quotas["quotas"][0]
        candidate = quotas["expert"]["quota_candidates"]["codex"]
        candidate.update(status="stale_or_unknown", eligible=True, usable_pct=None)
        with (
            patch("oksoko.web.load_global_config", return_value=GlobalConfig()),
            patch("oksoko.web.is_conversation_project", return_value=False),
        ):
            for telemetry in ("stale", "unknown"):
                with self.subTest(telemetry=telemetry):
                    quota["status"] = telemetry
                    status, payload, _ = panel.request("GET", "/api/agents/status?project_id=sample")
                    self.assertEqual(status, 200, payload)
                    card = payload["agents"][0]
                    self.assertEqual(card["quota"]["status"], telemetry)
                    self.assertTrue(card["routable"])
                    self.assertNotIn("registration", card)
                    self.assertEqual(card["blockers"], [])
                    self.assertEqual(card["next_action"], "none")

    def test_projects_outside_folder_picker_and_excluded_folders_cannot_plan_routing(self):
        panel = panel_http.PanelHandlerTests()
        panel.setUp()
        engine = panel.server.jobs.engine
        root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        folders = WorkFolders(["generated"], ())
        folders.root = root / "picker"
        panel.server.onboarding.folders = folders
        engine.project_overlaps_installed_source.return_value = False
        projects = [
            SimpleNamespace(project_id=key, name=key, canonical_path=str(path), allowed_providers=["codex"],
                            workspace_type=SimpleNamespace(value="development"))
            for key, path in [("inside", folders.root / "inside"), ("outside", root / "outside"),
                              ("excluded", folders.root / "generated")]
        ]
        for project in projects:
            Path(project.canonical_path).mkdir(parents=True)
        by_path = {Path(project.canonical_path): project for project in projects}
        engine.store.get_project_by_path.side_effect = by_path.get
        engine.store.list_projects.return_value = projects
        panel.server.conversations = None
        panel.server.work = SimpleNamespace(folders=folders)
        with (
            patch("oksoko.web.is_conversation_project", return_value=False),
            patch("oksoko.web._ui_preferences", return_value=("en", "simple")),
        ):
            code, payload, _ = panel.request("GET", "/api/projects")
        self.assertEqual(code, 200, payload)
        self.assertEqual({project["id"]: project["routing_configurable"] for project in payload["projects"]},
                         {"inside": True, "outside": False, "excluded": False})
        self.assertEqual({project["id"]: project["work_folder"] for project in payload["projects"]},
                         {"inside": "inside", "outside": None, "excluded": None})
        self.assertTrue(all(project["writable"] for project in payload["projects"]))
        for project in payload["projects"]:
            self.assertIs(project["auto_failover"], False)

    @patch("oksoko.client_integrations.audit_client_integrations", return_value={"profiles": []})
    def test_clients_require_a_live_queue_with_no_stop_request(self, _audit):
        live = SimpleNamespace(is_alive=lambda: True)
        stop = threading.Event()
        stopping = threading.Event()
        stopping.set()
        for case, work, expected in (
            ("absent", None, False),
            ("missing thread", SimpleNamespace(_stop=stop), False),
            ("missing stop", SimpleNamespace(_thread=live), False),
            ("unknown stop", SimpleNamespace(_thread=live, _stop=SimpleNamespace(is_set=lambda: None)), False),
            ("dead", SimpleNamespace(_thread=threading.Thread(), _stop=stop), False),
            ("running", SimpleNamespace(_thread=live, _stop=stop), True),
            ("stopping", SimpleNamespace(_thread=live, _stop=stopping), False),
        ):
            with self.subTest(case=case):
                panel = panel_http.PanelHandlerTests()
                panel.setUp()
                if work is not None:
                    panel.server.work = work
                code, payload, _ = panel.request("GET", "/api/integrations/clients")
                self.assertEqual(code, 200, payload)
                self.assertIs(payload["queue_running"], expected)


@unittest.skipUnless(os.name == "posix", "POSIX executable fixture")
class InstallDetectionTests(unittest.TestCase):
    def test_package_manager_success_still_requires_real_discovery_and_version(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        provider = root / "qwen"
        seen = root / "version-checked"

        def install(argv, timeout):
            provider.write_text(f"#!{sys.executable} -I\n"
                                "import sys\nfrom pathlib import Path\n"
                                "assert sys.argv[1:] == ['--version']\n"
                                f"Path({str(seen)!r}).touch()\n"
                                "raise SystemExit(1)\n", encoding="utf-8")
            provider.chmod(0o700)
            return subprocess.CompletedProcess(argv, 0, "", "")

        installer = ProviderInstaller(platform="linux", npm=str(root / "npm"), runner=install)
        make_thread = threading.Thread
        workers = []

        def start_worker(**kwargs):
            worker = make_thread(**kwargs)
            workers.append(worker)
            return worker

        with (
            patch.dict(os.environ, {"HOME": str(root), "PATH": str(root)}, clear=True),
            patch("oksoko.provider_install.threading.Thread", side_effect=start_worker),
        ):
            installer.start("qwen", confirmed=True)
            self.assertEqual(len(workers), 1)
            workers[0].join(timeout=5)
            self.assertFalse(workers[0].is_alive())
            self.assertTrue(seen.exists())
            self.assertEqual(installer.status("qwen")["state"], "failed")
            seen.unlink()
            provider.write_text(provider.read_text(encoding="utf-8").replace("SystemExit(1)", "SystemExit(0)"),
                                encoding="utf-8")
            self.assertEqual(installer.recheck("qwen"), {"detected": True})
            self.assertTrue(seen.exists())
            self.assertEqual(installer.status("qwen")["state"], "succeeded")


@unittest.skipUnless(shutil.which("node"), "Node.js is required to execute the panel modules")
class PanelBrowserTests(unittest.TestCase):
    def browser(self, scenario, *, tz="Europe/Istanbul"):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        shutil.copytree(panel_ui.STATIC / "js", root / "js")
        (root / "package.json").write_text('{"type":"module"}', encoding="utf-8")
        result = subprocess.run(["node", "--input-type=module"], input=panel_ui.BROWSER + scenario,
                                cwd=root, env={**os.environ, "TZ": tz}, capture_output=True, text=True,
                                timeout=20, check=False)
        self.assertEqual(result.returncode, 0, result.stderr + result.stdout)

    def test_ready_agent_shows_stale_quota_note_and_ineligible_project_offers_defaults(self):
        self.browser(r"""
const {mountAgents} = await import("./js/views/agents.js");
const {store} = await import("./js/store.js");
store.projectId = "outside";
const base = {id: "codex", kind: "codex", state: "ready", admitted: true, checkable: true};
const requests = [];
globalThis.fetch = async (path, options) => {
  if (path === "/api/onboarding/status") return json({allowed_providers: [], routing_policy: "AUTO"});
  if (path === "/api/projects") return json({projects: [
    {id: "outside", name: "Outside", writable: true, routing_configurable: false, providers: []},
  ]});
  if (path === "/api/onboarding/plan") {
    requests.push(JSON.parse(options.body));
    return json({plan: {blockers: [], changes: {target: "global",
      allowed_providers: {before: [], after: ["codex"]},
      routing_policy: {before: "AUTO", after: "AUTO"}}}});
  }
  assert.fail(path);
};
const view = mountAgents(context);
view.update({agents: [{...base, routable: true, quota: {status: "stale", remaining_pct: 0}}]});
assert.ok(stage.querySelector(".pill.ok").textContent.includes(t("ready")));
assert.ok(stage.textContent.includes(t("quotaTelemetryStale")));
view.update({agents: [{...base, routable: false, allowed: false, reason: "project_excluded",
  next_action: "allow_routing"}]});
click(stage, t("allowRouting", {name: "Codex"}));
await flush();
assert.deepEqual(requests, [{providers: ["codex"], routing_policy: "AUTO"}]);
assert.ok(!dialogs.textContent.includes(t("allowProjectRouting", {project: "Outside"})));
""")

    def test_excluded_paths_in_new_digest_are_reviewed_before_apply(self):
        self.browser(r"""
const {mountProjects} = await import("./js/views/projects.js");
const project = {id: "p", name: "Example", providers: ["codex"], writable: true};
const delivery = {task_id: "written", verified: true, file_count: 1, files: [],
  manifest_sha256: "listed", diff_summary: {added: 1, modified: 0, deleted: 0}};
let inspected = false;
globalThis.fetch = async path => {
  if (path === "/api/projects") return json({projects: [project]});
  if (path === "/api/projects/p") return json({writable: true, settings: {}, jobs: []});
  if (path.endsWith("/deliverables")) return json({deliverables: [delivery]});
  if (path.endsWith("/preview")) return json({manifest_sha256: "current", lines: [], proof: {claims: []}});
  if (path.endsWith("/deliverables/written")) {
    inspected = true;
    return json({...delivery, manifest_sha256: "current",
      ignored_files: ["custom/output"], skipped_sensitive_files: ["private/settings"]});
  }
  assert.fail(path);
};
const view = mountProjects(context);
await view.refresh();
click(stage, t("deliverables") + "1");
await flush();
click(stage, t("preview"));
await flush();
assert.equal(inspected, true);
assert.ok(dialogs.textContent.includes(t("deliveryExclusionsRefusal")));
assert.match(dialogs.textContent, /custom\/output/);
assert.match(dialogs.textContent, /private\/settings/);
// A delivery that cannot be applied can still be rejected.
assert.deepEqual(dialogs.querySelector(".delivery-actions").querySelectorAll("button")
  .map(button => button.textContent), [t("deliveryReject")]);
assert.ok(!dialogs.querySelectorAll("button").some(button => button.textContent === t("apply")));
""")

    def test_repeated_local_hour_requires_an_explicit_occurrence(self):
        self.browser(r"""
const {mountChat} = await import("./js/views/chat.js");
const requests = [];
globalThis.fetch = async (path, options) => {
  assert.equal(path, "/api/work");
  requests.push(JSON.parse(options.body).run_at);
  return json({job: {id: "run", status: "queued"}});
};
mountChat(context);
for (const hour of ["05", "06"]) {
  click(stage, t("assignShort"));
  stage.querySelector("form").fire("submit");
  const assign = dialogs.lastElementChild;
  const form = assign.querySelector("form");
  const mode = assign.querySelector("select");
  mode.value = "autopilot";
  mode.fire("change");
  assign.querySelector("textarea").value = "Example";
  const date = assign.querySelectorAll("input").find(node => node.getAttribute("type") === "datetime-local");
  date.value = "2026-11-01T01:30";
  date.fire("input");
  const occurrence = assign.querySelectorAll("select").at(-1);
  assert.equal(occurrence.parent.hidden, false);
  assert.deepEqual(occurrence.options.map(option => option.value),
    ["", "2026-11-01T05:30:00.000Z", "2026-11-01T06:30:00.000Z"]);
  form.fire("submit");
  await flush();
  assert.equal(assign.open, true);
  assert.ok(assign.textContent.includes(t("workScheduleChooseOccurrence")));
  occurrence.value = `2026-11-01T${hour}:30:00.000Z`;
  form.fire("submit");
  await flush();
  assert.equal(assign.open, false);
}
assert.deepEqual(requests, ["2026-11-01T05:30:00.000Z", "2026-11-01T06:30:00.000Z"]);
""", tz="America/New_York")

    def test_phone_settings_controls_and_single_tap_lock(self):
        css = (panel_ui.STATIC / "css/views.css").read_text(encoding="utf-8")
        self.assertRegex(css, re.compile(r"@media \(max-width: 639px\)\s*\{\s*\.health \.desktop-controls \{ display: none; \}"))
        self.assertIn(".health .mobile-lock, .mobile-settings { display: grid;", css)
        self.browser(r"""
let logoutCalls = 0;
globalThis.fetch = async path => {
  if (path === "/api/auth/session") return json({csrf_token: "fixture"});
  if (path === "/api/ui/preferences") return json({lang: "tr", mode: "simple"});
  if (path === "/api/auth/logout") {
    logoutCalls++;
    return json({logged_out: true});
  }
  if (path === "/api/work") return json({jobs: []});
  if (path === "/api/projects") return json({projects: []});
  if (path === "/api/chats") return json({chats: []});
  if (path === "/api/agents/status") return json({agents: []});
  if (path === "/api/setup/status") return json({ready: true});
  if (path === "/api/telegram/status") return json({configured: false});
  if (path === "/api/settings/runtime") return json({auto_failover: false});
  assert.fail(path);
};
location.hash = "#/settings";
await import("./js/app.js");
await flush();
const desktop = app.querySelector(".desktop-controls");
assert.ok(desktop.querySelector(".theme-toggle"));
const settings = app.querySelector(".settings-form");
assert.ok(settings.querySelector(".theme-toggle"));
assert.deepEqual(settings.querySelector("select").options.map(option => option.value), ["en", "tr"]);
assert.ok(settings.querySelectorAll("button").some(node => node.textContent === t("lock")));
const shortcut = app.querySelector(".health").querySelector(".mobile-lock");
assert.equal(shortcut.getAttribute("aria-label"), t("lock"));
shortcut.fire("click");
await flush();
assert.equal(logoutCalls, 1);
assert.ok(app.querySelector(".unlock"));
process.exit(0);
""")
