"""Offline HTTP and persistence regressions for the R3 panel fixes."""

from __future__ import annotations

import http.client
import io
import json
import shutil
import subprocess
import tempfile
import threading
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from oksoko.config import GlobalConfig
from oksoko.panel_i18n import translate
from oksoko.provider_install import ProviderInstaller
from oksoko.web import LOOPBACK, _PanelHandler, _PanelSessions, _agent_reason_text
from tests import test_v066_panel_ui as panel_ui
from tests.test_v04_onboarding_and_remote import PanelHarness


class PanelHandlerTests(unittest.TestCase):
    def setUp(self):
        self.project = SimpleNamespace(allowed_providers=["codex", "opencode"], canonical_path="/fixture/project")
        engine = Mock()
        engine.store._read_only = False
        engine.store.get_project.return_value = self.project
        engine.paths.conversations_dir = Path("/fixture/conversations")
        engine.registry.get.return_value = None
        engine._no_percentage_telemetry.side_effect = lambda name: name == "opencode"
        jobs = Mock(engine=engine)
        jobs.quota_state.return_value = {
            "clock_skew_suspected": False,
            "quotas": [{"name": "codex", "status": "available", "remaining_pct": 30, "reset_at": None},
                       {"name": "opencode", "status": "unknown", "remaining_pct": None, "reset_at": None}],
            "expert": {"hard_quota_threshold_pct": 25, "quota_candidates": {
                "codex": {"eligible": False, "status": "hard_quota_threshold", "usable_pct": 20},
                "opencode": {"eligible": False, "status": "hard_quota_unknown", "usable_pct": None,
                             "explicit_only": True},
            }},
        }
        onboarding = Mock()
        onboarding.status.return_value = {
            "providers": [{"name": name, "admitted": True, "allowed": True, "authenticated": True, "installed": True}
                          for name in self.project.allowed_providers],
            "setup_check": {"tools": {}, "platform": {}},
            "optional_provider_discovery": {"providers": {}}, "workspaces": [],
        }
        onboarding.verified_billing_binding.return_value = None
        setup = Mock()
        setup.status.side_effect = lambda **kwargs: {
            "optional_providers": [],
            "providers": [{"id": name, "kind": name, "detected": True, "state": "ready"}
                          for name in self.project.allowed_providers],
        }
        installer = Mock()
        installer.status.return_value = {}
        self.server = SimpleNamespace(
            host="127.0.0.1:3100", origin="http://127.0.0.1:3100",
            token="fixture-panel-token", jobs=jobs, onboarding=onboarding, setup_wizard=setup,
            provider_installer=installer, telegram_service=Mock(), telegram_pairing=Mock(),
            _config_lock=threading.Lock(),
        )

    def request(self, method, path, body=None, *, language="en", session=None):
        headers = [f"{method} {path} HTTP/1.1", f"Host: {self.server.host}", f"Accept-Language: {language}"]
        if session is None:
            headers.append(f"Authorization: Bearer {self.server.token}")
        else:
            key, csrf = session
            headers.extend([f"Cookie: oksoko_session={key}", f"X-Oksoko-CSRF: {csrf}"])
        data = b""
        if method == "POST":
            headers.append(f"Origin: {self.server.origin}")
        if body is not None:
            data = json.dumps(body).encode()
            headers.extend(["Content-Type: application/json", f"Content-Length: {len(data)}"])
        peer = Mock()
        peer.makefile.return_value = io.BytesIO("\r\n".join(headers).encode() + b"\r\n\r\n" + data)
        output = io.BytesIO()
        peer.sendall.side_effect = output.write
        _PanelHandler(peer, (LOOPBACK, 32000), self.server)
        response = http.client.HTTPResponse(Mock(makefile=lambda *_: io.BytesIO(output.getvalue())))
        response.begin()
        return response.status, json.loads(response.read()), response.headers

    def test_project_query_threshold_telemetry_and_doctor(self):
        with patch("oksoko.web.load_global_config", return_value=GlobalConfig()), \
             patch("oksoko.web.is_conversation_project", return_value=False), \
             patch("oksoko.web.OpenCodeAdapter.verified_free_models",
                   return_value=(None, ("opencode/fixture-free",))) as models, \
             patch("oksoko.web.find_executable_on_path", return_value=None):
            status, payload, _ = self.request("GET", "/api/agents/status?project_id=sample", language="tr")
            doctor, diagnostics, _ = self.request("GET", "/api/system/doctor?project_id=sample", language="tr")
            models.return_value = (None, ())
            unavailable, empty, _ = self.request("GET", "/api/agents/status?project_id=sample", language="tr")
            self.assertEqual(unavailable, 200)
            self.assertFalse(empty["agents"][1]["routable"])
            self.assertEqual(empty["agents"][1]["blockers"][0]["code"], "provider_unavailable")
            for suffix in ("?other=sample", "?project_id=sample&project_id=sample", "?project_id="):
                self.assertEqual(self.request("GET", "/api/agents/status" + suffix)[0], 400)
            self.assertEqual(self.request("POST", "/api/projects/sample/media/extract?project_id=sample")[0], 400)
        self.assertEqual((status, doctor), (200, 200), (payload, diagnostics))
        self.server.jobs.engine.store.get_project.assert_called_with("sample")
        codex, opencode = payload["agents"][:2]
        self.assertFalse(codex["routable"])
        self.assertEqual(codex["quota"]["usable_pct"], 20)
        self.assertEqual(codex["quota"]["hard_threshold_pct"], 25)
        self.assertEqual(codex["blockers"], [{"code": "quota_below_threshold", "text":
            translate("tr", "agent.reason.quota_below_threshold", usable=20, threshold=25)}])
        self.assertTrue(opencode["routable"])
        self.assertTrue(opencode["quota"]["telemetry_exception"])
        guide = diagnostics["provider_guidance"][0]
        self.assertEqual(guide["next_action"], codex["next_action"])
        self.assertEqual(guide["message"], codex["blockers"][0]["text"])

    def test_telegram_start_reason_and_newer_config_are_localized(self):
        self.server.telegram_service.start.return_value = {
            "active": False, "state": "stopped", "detail": "The Telegram bot exited or could not acquire its lock.",
        }
        status, payload, _ = self.request("POST", "/api/telegram/service", {"action": "start"}, language="tr")
        self.assertEqual(status, 503, payload)
        self.assertEqual(payload["detail"], translate("tr", "telegram.service.exited"))
        self.assertIn(payload["detail"], payload["error"])

        with patch("oksoko.web.load_global_config", side_effect=ValueError("Unknown global configuration fields.")):
            status, payload, _ = self.request("GET", "/api/agents/status", language="tr")
        self.assertEqual((status, payload), (409, {"code": "config_newer",
                                                 "error": translate("tr", "error.config_newer")}))

    def test_logout_survives_reload_when_snapshot_replace_fails(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory(dir="/tmp")))
        path = root / "sessions.json"
        self.server.sessions = _PanelSessions(path)
        session = self.server.sessions.issue(self.server.origin)
        self.assertEqual(_PanelSessions(path).csrf(session[0], self.server.origin), session[1])

        with patch("oksoko.web.os.replace", side_effect=OSError("fixture write error")):
            status, payload, headers = self.request("POST", "/api/auth/logout", session=session)
        self.assertEqual((status, payload), (200, {"logged_out": True}))
        self.assertIn("Max-Age=0", headers["Set-Cookie"])
        self.server.sessions = _PanelSessions(path)
        self.assertEqual(self.request("GET", "/api/auth/session", session=session)[0], 401)
        self.assertEqual(list(root.iterdir()), [])

    def test_recheck_probes_without_running_installer(self):
        runner = Mock(side_effect=AssertionError("package manager was called"))
        self.server.provider_installer = ProviderInstaller(runner=runner, npm="/fixture/npm", platform="linux")
        with patch("oksoko.provider_install._verify_provider_cli", side_effect=[False, True]) as detect:
            for expected in (False, True):
                status, payload, _ = self.request("POST", "/api/agents/qwen/install", {"recheck": True})
                self.assertEqual((status, payload), (200, {"detected": expected}))
        self.assertEqual(detect.call_count, 2)
        runner.assert_not_called()

    def test_provider_recovery_and_quota_reasons_are_distinct(self):
        for lang in ("en", "tr"):
            hints = [_agent_reason_text(lang, kind, "sign_in_required", "signin")
                     for kind in ("opencode", "qwen", "gemini", "aider")]
            self.assertEqual(len(set(hints)), 4)
            reasons = [_agent_reason_text(lang, "codex", "quota_" + kind, "refresh_quota")
                       for kind in ("unknown", "stale", "exhausted", "reserved")]
            self.assertEqual(len(set(reasons)), 4)


class SetupAndRoutingTests(PanelHarness):
    def test_setup_verifies_the_account_and_reports_policy_refusal(self):
        from oksoko.adapters.fake import FakeAdapter
        from oksoko.config import save_global_config

        self.engine.registry.register(FakeAdapter("codex"))
        save_global_config(self.engine.paths, GlobalConfig(allowed_providers=["codex"], routing_policy="LOCAL_ONLY"))
        code, payload, _ = self.request("POST", "/api/setup/providers", {"providers": ["codex"]})
        self.assertEqual(code, 200, payload)
        result, = payload["verification"]
        self.assertTrue(result["authenticated"])
        self.assertFalse(result["admitted"])
        self.assertFalse(result["routing_allowed"])
        self.assertEqual(result["reason"], "routing_policy")
        self.assertEqual(result["message"], translate("en", "signin.routing_policy"))

    def test_add_project_provider_is_additive_and_requires_current_approval(self):
        from oksoko.adapters.fake import FakeAdapter

        self.engine.registry.register(FakeAdapter("second"))
        self.engine.registry.register(FakeAdapter("third"))
        folder = self.projects / "first-site"
        project = self.engine.init_project(folder, allowed_providers=["fixture"])
        self.request("POST", "/api/onboarding/verify", {"providers": ["fixture", "second", "third"]})
        request = {"project_id": project.project_id, "add_provider": "second"}
        code, payload, _ = self.request("POST", "/api/onboarding/plan", request)
        self.assertEqual(code, 200, payload)
        plan = payload["plan"]
        self.assertEqual(plan["changes"]["allowed_providers"]["after"], ["fixture", "second"])
        approval = {"plan": plan["request"], "digest": plan["digest"], "approved": True}
        self.engine.update_project_config(folder, allowed_providers=["fixture", "third"])
        self.assertEqual(self.request("POST", "/api/onboarding/complete", approval)[0], 409)
        code, payload, _ = self.request("POST", "/api/onboarding/plan", request)
        self.assertEqual(code, 200, payload)
        approval["digest"] = payload["plan"]["digest"]
        code, result, _ = self.request("POST", "/api/onboarding/complete", approval)
        self.assertEqual(code, 200, result)
        updated = self.engine.store.get_project(project.project_id)
        self.assertEqual(updated.allowed_providers, ["fixture", "third", "second"])
        self.assertEqual(updated.routing_policy, project.routing_policy)

        # A project folder reached through a linked parent keeps the same choices.
        link = self.projects.parent / "linked-parent"
        link.symlink_to(self.projects.resolve().parent, target_is_directory=True)
        with patch.object(self.server.onboarding.folders, "root", link / self.projects.name):
            code, payload, _ = self.request("POST", "/api/onboarding/plan", request)
        self.assertEqual(code, 200, payload)


@unittest.skipUnless(shutil.which("node"), "Node.js is required to execute the panel modules")
class PanelBrowserTests(unittest.TestCase):
    def test_project_choice_detection_recheck_and_unknown_labels(self):
        scenario = r"""
const {reasonLabel} = await import("./js/i18n.js");
const {installCli, mountAgents} = await import("./js/views/agents.js");
const {store} = await import("./js/store.js");
store.projectId = "selected";
const agent = {id: "qwen", kind: "qwen", state: "blocked", reason: "project_excluded",
  admitted: true, allowed: false, next_action: "allow_routing", checkable: true};
const mutations = [];
globalThis.fetch = async (path, options) => {
  const body = options.body && JSON.parse(options.body);
  if (options.method === "POST") mutations.push([path, body]);
  if (path === "/api/onboarding/status") return json({allowed_providers: ["claude"], routing_policy: "AUTO"});
  if (path === "/api/projects") return json({projects: [{id: "selected", name: "Example", providers: ["codex"], routing_configurable: true}]});
  if (path === "/api/onboarding/plan") return json({plan: {blockers: [], changes: {
    allowed_providers: {before: ["codex"], after: ["codex", "qwen"]},
    routing_policy: {before: "AUTO", after: "AUTO"}, target: "workspace",
  }}});
  if (path === "/api/setup/ollama/models") return json({models: []});
  if (path === "/api/agents/qwen/install") return json({detected: true});
  if (path === "/api/agents/status") return json({agents: [{...agent, state: "sign_in"}]});
  assert.fail(path);
};
const view = mountAgents(context);
view.update({agents: [agent]});
click(stage, t("allowRouting", {name: "Qwen Code"}));
await flush();
assert.deepEqual(mutations, []);
assert.ok(dialogs.textContent.includes(t("allowDefaultRouting")));
click(dialogs, t("allowProjectRouting", {project: "Example"}));
await flush();
assert.deepEqual(mutations, [["/api/onboarding/plan", {project_id: "selected", add_provider: "qwen"}]]);
assert.ok(dialogs.textContent.includes(t("reviewPlan")));

installCli(context, {...agent, install: {method: "npm", state: "failed", exit_code: 0}});
click(dialogs, t("recheckDetection"));
await flush();
assert.deepEqual(mutations.at(-1), ["/api/agents/qwen/install", {recheck: true}]);
assert.ok(dialogs.textContent.includes(t("install_succeeded")));
assert.equal(t("future_status_value"), t("unknown"));
assert.equal(reasonLabel("future_reason_key"), t("unknown"));
assert.equal(reasonLabel("Readable failure detail."), "Readable failure detail.");
"""
        root = Path(self.enterContext(tempfile.TemporaryDirectory(dir="/tmp")))
        shutil.copytree(panel_ui.STATIC / "js", root / "js")
        (root / "package.json").write_text('{"type":"module"}', encoding="utf-8")
        result = subprocess.run(["node", "--input-type=module"], input=panel_ui.BROWSER + scenario,
                                text=True, cwd=root, capture_output=True, timeout=20, check=False)
        self.assertEqual(result.returncode, 0, result.stderr + result.stdout)
