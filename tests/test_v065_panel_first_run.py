"""State regressions for first-run Agents, setup, and chat in the unified panel."""

import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from oksoko.adapters.fake import FakeAdapter
from oksoko.config import GlobalConfig, save_global_config
from oksoko.models import Availability, QuotaSnapshot, QuotaWindow
from oksoko.panel_i18n import translate, translate_service_text
from tests.test_v04_onboarding_and_remote import PanelHarness
from tests.test_v066_panel_ui import BROWSER, STATIC


class FirstRunApiTests(PanelHarness):
    def configure(self, config):
        save_global_config(self.engine.paths, config)
        self.engine.config = self.engine.router.config = config

    def test_verify_refreshes_the_admitted_profile_before_reporting_ready(self):
        name = "codex"
        quota = QuotaSnapshot(name, Availability.AVAILABLE, confidence="high",
                              windows=(QuotaWindow("fixture", remaining_pct=80),))
        adapter = FakeAdapter(name, quota_snapshot=quota)
        self.engine.registry.register(adapter)
        self.engine.registry.register(FakeAdapter("gemini"))
        self.configure(GlobalConfig(allowed_providers=[name], hard_quota_threshold_pct=25))
        self.enterContext(patch("oksoko.web.find_executable_on_path",
                                side_effect=lambda provider: "/fixture/bin/gemini" if provider == "gemini" else None))
        self.enterContext(patch("oksoko.onboarding.discover_optional_providers", return_value={
            "providers": {name: {"client_status": "cli_found"}},
        }))

        def agent(provider):
            status, payload, _ = self.request("GET", "/api/agents/status")
            self.assertEqual(status, 200, payload)
            return next(item for item in payload["agents"] if item["id"] == provider)

        for provider in (name, "gemini"):
            before = agent(provider)
            self.assertEqual(before["next_action"], "verify")
            self.assertEqual(before["blockers"], [{"code": "unchecked", "text": translate("en", "agent.reason.verify")}])

        with patch.object(adapter, "probe_quota", wraps=adapter.probe_quota) as probe:
            status, payload, _ = self.request("POST", "/api/setup/providers", {"providers": [name]})
            self.assertEqual(status, 200, payload)
            self.assertTrue(payload["verification"][0]["routing_allowed"])
            probe.assert_called_once_with()
        after = agent(name)
        self.assertTrue(after["routable"], after)
        self.assertEqual(after["quota"]["remaining_pct"], 80)
        self.assertEqual(after["blockers"], [])
        self.assertEqual(after["next_action"], "none")
        with patch.object(adapter, "probe_quota", wraps=adapter.probe_quota) as probe:
            status, payload, _ = self.request("POST", "/api/onboarding/verify",
                                               {"providers": [name], "refresh_quota": True})
            self.assertEqual(status, 200, payload)
            probe.assert_called_once_with()

        with patch.object(self.unverified, "probe_quota") as probe:
            status, payload, _ = self.request("POST", "/api/onboarding/verify",
                                               {"providers": ["unverified"], "refresh_quota": True})
            self.assertEqual(status, 200, payload)
            self.assertFalse(payload["providers"][0]["admitted"])
            probe.assert_not_called()

    def test_chat_setup_failure_has_a_code_and_keeps_legacy_error_translation(self):
        self.configure(GlobalConfig())
        status, payload, _ = self.request("POST", "/api/chats", {})
        self.assertEqual(status, 503, payload)
        self.assertEqual(payload["code"], "chat_no_service")
        self.assertFalse(payload["retryable"])
        self.assertEqual(translate_service_text("en", "Bir proje klasörü seç."),
                         translate("en", "error.folder_missing"))


@unittest.skipUnless(shutil.which("node"), "Node.js is required for panel state tests")
class FirstRunUiTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.module_dir = Path(cls.enterClassContext(tempfile.TemporaryDirectory()))
        shutil.copytree(STATIC / "js", cls.module_dir / "js")
        (cls.module_dir / "package.json").write_text('{"type":"module"}', encoding="utf-8")

    def browser(self, scenario):
        result = subprocess.run(
            ["node", "--input-type=module"], input=BROWSER + scenario, text=True, cwd=self.module_dir,
            capture_output=True, timeout=20, check=False,
        )
        self.assertEqual(result.returncode, 0, result.stderr + result.stdout)

    def test_wizard_selects_install_or_verify_and_respects_dismissal(self):
        self.browser(r"""
const {showSetup} = await import("./js/components/setup-modal.js");
const {applyPreferences} = await import("./js/i18n.js");
applyPreferences({lang: "en"});
const codex = {id: "codex", kind: "codex", checkable: true, detected: false, state: "missing",
  install: {method: "manual", url: "https://example.test/official"}};
const profile = {id: "claude-profile", kind: "claude", label: "Account 5", checkable: true, detected: true,
  authenticated: false, state: "sign_in"};
const ready = {id: "agy", kind: "agy", detected: true, checkable: true, ready: true, state: "ready"};
const setup = {next_step: "providers", steps: {system: true}, providers: [codex, profile, ready]};
const requests = [];
globalThis.fetch = async (path, options) => {
  requests.push([path, JSON.parse(options.body)]);
  return json({...setup, verification: [{name: profile.id, message: t("signInNotVerified")}]});
};
const openProviders = dialog => {
  const purpose = dialog.querySelectorAll("label").find(label => label.textContent === "In the web panel");
  const checkbox = purpose.querySelector("input");
  checkbox.checked = true;
  checkbox.fire("change");
  click(dialog, t("continue"));
};
const selectProvider = (dialog, id) => {
  const select = dialog.querySelector("select");
  select.value = id;
  select.fire("change");
};
let dialog = showSetup(context, setup);
openProviders(dialog);
selectProvider(dialog, codex.id);
assert.equal(dialog.querySelector("a").href, codex.install.url);
assert.ok(dialog.querySelector("a").className.includes("copper"));
assert.ok(dialog.textContent.includes(t("setupAgentMissing", {name: "Codex"})));
assert.equal(dialog.querySelectorAll("button").some(btn => btn.textContent === t("verify")), false);
const select = dialog.querySelector("select");
assert.deepEqual(select.options.map(option => option.textContent), [
  "Codex · " + t("missing"), "Claude · Account 5 · Installed · sign-in required", "Antigravity · " + t("ready"),
]);
selectProvider(dialog, profile.id);
assert.equal(dialog.querySelector("a").href, "#/agents?id=claude-profile");
click(dialog, t("verify"));
await flush();
assert.deepEqual(requests, [["/api/setup/providers", {providers: [profile.id]}]]);
click(dialog, t("setupLater"));
assert.equal(showSetup(context, setup), undefined);
dialog = showSetup(context, setup, true);
assert.equal(dialog.open, true);
dialog.close();
const changed = {...setup, providers: [{...codex, detected: true, state: "unchecked"}, profile, ready]};
location.hash = "#/agents?id=codex";
assert.equal(showSetup(context, changed), undefined);
location.hash = "#/chat";
dialog = showSetup(context, changed);
assert.equal(dialog.open, true);
openProviders(dialog);
selectProvider(dialog, codex.id);
assert.equal(dialog.querySelectorAll("button").some(btn => btn.textContent === t("verify")), true);
""")

    def test_chat_notice_tracks_agent_state_and_preserves_the_draft_after_failure(self):
        self.browser(r"""
const {mountChat} = await import("./js/views/chat.js");
const codex = {id: "codex", kind: "codex", state: "missing"};
const view = mountChat(context);
const form = stage.querySelector("form");
for (const [agent, key] of [
  [codex, "chatNoAgentInstalled"],
  [{...codex, state: "sign_in", authenticated: false}, "chatNoAgentSignedIn"],
  [{...codex, state: "ready", allowed: false, authenticated: true}, "chatNoAgentAllowed"],
  [{...codex, state: "ready", allowed: true, reason: "quota_exhausted"}, "chatNoAgentQuota"],
]) {
  view.update({agents: [agent]});
  const notice = stage.querySelector("a").parent;
  assert.equal(notice.hidden, false);
  assert.equal(notice.parent.children[notice.parent.children.indexOf(notice) + 1], form);
  assert.ok(notice.textContent.includes(t(key)));
  assert.equal(stage.querySelector("a").href, "#/agents");
}
view.update({agents: [{...codex, state: "ready", allowed: true, routable: true}]});
assert.equal(stage.querySelector("a").parent.hidden, true);
globalThis.fetch = async path => {
  if (path === "/api/chats") return json({chat: {id: "chat", messages: []}});
  assert.equal(path, "/api/chats/chat/messages");
  return json({code: "chat_capacity", retryable: true, error: "No capacity"}, 503);
};
const editor = form.querySelector("textarea");
editor.value = "Keep this draft";
editor.fire("input");
form.fire("submit");
await flush();
assert.equal(editor.value, "Keep this draft");
assert.ok(stage.querySelector("a").parent.textContent.includes(t("chatNoAgentQuota")));
assert.ok(!form.querySelectorAll("button").some(btn => btn.textContent === t("chatNewAttempt")));
const {store} = await import("./js/store.js");
assert.equal(store.drafts.get("chat"), "Keep this draft");
""")

    def test_card_actions_match_state_and_profile_label_is_used_in_chips_and_attribution(self):
        self.browser(r"""
const {agentPill, mountAgents} = await import("./js/views/agents.js");
const {mountChat} = await import("./js/views/chat.js");
const gemini = {id: "gemini", kind: "gemini", state: "unchecked", reason: "unchecked",
  next_action: "verify", checkable: true, routable: false};
const codex = {id: "codex-account", kind: "codex", label: "Account 5", state: "ready",
  checkable: true, reason: "quota_unknown", next_action: "refresh_quota", routable: false};
const agents = [gemini, codex];
let routes = [];
globalThis.fetch = async (path, options) => {
  routes.push(path);
  if (path === "/api/onboarding/verify") {
    assert.deepEqual(JSON.parse(options.body), {providers: [codex.id], refresh_quota: true});
    return json({providers: [{name: codex.id, admitted: true, message: "Verified"}]});
  }
  if (path.includes("include=attribution")) return json({attribution: [
    {subtask: 0, attempts: [{number: 1, profile: codex.id, status: "failed"}]},
  ]});
  if (path === "/api/work/work") return json({job});
  assert.fail(path);
};
const view = mountAgents({...context, refresh: async () => {
  view.update({agents: [gemini, {...codex, reason: null, next_action: "none", routable: true}]});
}});
view.update({agents});
const unchecked = document.getElementById("agent-gemini");
assert.equal(unchecked.querySelector("[data-agent-action]").textContent, t("verify"));
assert.ok(unchecked.textContent.includes(t("nextAction_verify")));
assert.ok(!unchecked.textContent.includes(t("nextAction_confirm_billing")));
const pending = document.getElementById("agent-" + codex.id);
assert.equal(pending.querySelector(".pill").textContent, t("quotaPending"));
assert.equal(stage.querySelector(".quick-chat-bar").hidden, true);
assert.ok(agentPill(codex, true).textContent.startsWith("Codex · Account 5"));
assert.deepEqual(routes, []);
click(pending, t("refresh"));
await flush();
assert.deepEqual(routes, ["/api/onboarding/verify"]);
assert.equal(stage.querySelector(".quick-chat-bar").hidden, false);
const ready = document.getElementById("agent-" + codex.id);
assert.equal(ready.querySelector(".pill").textContent, t("ready"));
assert.equal(ready.querySelector("h2").textContent, "Codex · Account 5");

stage.replaceChildren();
const job = {id: "work", title: "Fixture", chat_id: null, status: "failed", error: "process_error"};
mountChat({...context, agents: () => agents}).update({jobs: [job]});
click(stage, t("workWhyFailed"));
await flush();
assert.ok(dialogs.textContent.includes("Codex · Account 5"));
""")

    def test_agents_starters_come_first_and_ollama_discovery_is_explicit(self):
        self.browser(r"""
const {mountAgents} = await import("./js/views/agents.js");
const requests = [];
globalThis.fetch = async path => {
  requests.push(path);
  assert.equal(path, "/api/setup/ollama/models");
  return json({models: []});
};
const agents = ["openrouter", "agy", "codex", "claude"].map(id => ({id, kind: id, state: "missing"}));
agents[0].configurable = true;
const view = mountAgents(context);
view.update({agents, ollamaInstalled: false});
const [starters, extras] = stage.querySelectorAll(".agent-grid");
assert.deepEqual(starters.children.map(item => item.id), ["agent-claude", "agent-codex", "agent-agy"]);
assert.equal(extras.parent.open, false);
assert.equal(extras.children[0].querySelector("[data-agent-action]").textContent, t("configureAgent"));
assert.deepEqual(requests, []);
location.hash = "#/agents?id=ollama";
view.locationChanged();
assert.equal(extras.parent.open, true);
click(document.getElementById("agent-ollama"), t("discover"));
await flush();
assert.deepEqual(requests, ["/api/setup/ollama/models"]);
""")

    def test_wrong_pair_code_keeps_advanced_closed_and_marks_only_pair_form(self):
        self.browser(r"""
location.hostname = "localhost";
globalThis.fetch = async path => {
  if (path === "/api/auth/session") return json({error: "No session"}, 401);
  assert.equal(path, "/api/access/pair");
  return json({error: "Eşleştirme kodu geçersiz."}, 401);
};
await import("./js/app.js");
await flush();
const advanced = app.querySelector("details");
const [pair, key] = app.querySelectorAll("form");
assert.equal(advanced.open, false);
assert.equal(key.querySelector("button").textContent, t("unlockWithKey"));
assert.notEqual(key.querySelector("button").textContent, pair.querySelector("button").textContent);
pair.querySelector("input").value = "BAD0-0000";
pair.fire("submit");
await flush();
assert.equal(advanced.open, false);
assert.equal(pair.querySelector(".error").hidden, false);
assert.equal(key.querySelector(".error").hidden, true);
""")

    def test_first_example_requires_project_account_and_explicit_submission(self):
        self.browser(r"""
const {showSetup} = await import("./js/components/setup-modal.js");
const {applyPreferences} = await import("./js/i18n.js");
applyPreferences({lang: "en"});
const account = {id: "codex", kind: "codex", detected: true, ready: true};
const setup = {ready: true, steps: {system: true, workspace: true}, providers: [account]};
const posts = [];
globalThis.fetch = async (path, options) => {
  if (path === "/api/projects") return json({projects: [{id: "p", name: "P", providers: ["codex"], writable: true}]});
  if (path === "/api/agents/status?project_id=p") return json({agents: [
    {...account, routable: true, registration: "a".repeat(64), account_binding: "b".repeat(64)},
  ]});
  assert.equal(path, "/api/jobs");
  posts.push(JSON.parse(options.body));
  return json({id: "r", status: "queued"});
};
const dialog = showSetup(context, setup, true);
const panel = dialog.querySelectorAll("input")[1];
panel.checked = true;
panel.fire("change");
click(dialog, t("continue"));
click(dialog, t("continue"));
await flush();
assert.equal(posts.length, 0);
click(dialog, "Run first read-only task");
await flush();
assert.equal(posts.length, 1);
assert.equal(posts[0].scope, "read_only");
assert.equal(posts[0].provider, "codex");
assert.equal(posts[0].first_task, true);
assert.equal(posts[0].first_registration, "a".repeat(64));
assert.equal(posts[0].first_account_binding, "b".repeat(64));
assert.equal(location.hash, "#/jobs?project=p&type=task&id=r");
""")

    def test_connection_panel_reviews_before_applying_and_remembers_backup(self):
        self.browser(r"""
const {mountSettings} = await import("./js/views/settings.js");
const {applyPreferences} = await import("./js/i18n.js");
applyPreferences({lang: "en"});
location.hash = "#/settings?tab=integrations";
const calls = [];
globalThis.fetch = async (path, options) => {
  if (path === "/api/projects") return json({projects: []});
  if (path === "/api/integrations/status") return json({clients: {}});
  if (path === "/api/integrations/clients") return json({writable: true, profiles: [
    {profile_id: "codex", skills: [{status: "missing"}], mcp: {status: "missing", mode: null}}]});
  calls.push([path, JSON.parse(options.body)]);
  return json(path.endsWith("preview") ? {changes: [{action: "create", path: "fixture"}], revision: "r"}
    : {backup_id: "backup", applied: true});
};
mountSettings(context);
await flush();
click(stage, t("preview"));
await flush();
assert.equal(calls.length, 1);
assert.deepEqual(calls[0][1], {profile: "codex", mode: "skill_only"});
click(dialogs, "Back up and apply");
await flush();
assert.equal(calls[1][1].confirmed, true);
assert.equal(calls[1][1].revision, "r");
assert.ok(stage.textContent.includes("Backup ID · backup"));
""")
