"""Exercise the packaged panel modules with a DOM fixture and mocked fetch."""

import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

from oksoko.models import TaskStatus


STATIC = Path(__file__).resolve().parents[1] / "src/oksoko/ui/static"
BROWSER = r"""
import assert from "node:assert/strict";
import {createHash} from "node:crypto";

Object.defineProperty(crypto.subtle, "digest", {value: async (algorithm, bytes) => {
  assert.equal(algorithm, "SHA-256");
  return Uint8Array.from(createHash("sha256").update(bytes).digest()).buffer;
}});

class Element {
  constructor(tag, text = "") {
    this.tag = tag;
    this.text = text;
    this.children = [];
    this.attributes = new Map();
    this.listeners = new Map();
    this.value = "";
    this.files = [];
    this.hidden = this.disabled = this.open = false;
    this.dataset = {};
    this.classList = {
      toggle: (name, enabled) => {
        const classes = new Set(this.className.split(" ").filter(Boolean));
        if (enabled) classes.add(name);
        else classes.delete(name);
        this.className = [...classes].join(" ");
      },
    };
  }
  get textContent() { return this.text + this.children.map(child => child.textContent).join(""); }
  set textContent(text) { this.replaceChildren(); this.text = String(text); }
  get id() { return this.attributes.get("id") || ""; }
  get href() { return this.attributes.get("href"); }
  set href(value) { this.setAttribute("href", value); }
  get className() { return this.attributes.get("class") || ""; }
  set className(value) { this.attributes.set("class", value); }
  get childNodes() { return this.children; }
  get firstChild() { return this.children[0]; }
  get lastElementChild() { return this.children.at(-1); }
  get options() { return this.children; }
  get isConnected() { return Boolean(this.parent?.isConnected || this.tag === "root"); }
  setAttribute(key, value) {
    this.attributes.set(key, value);
    if (["hidden", "disabled", "open"].includes(key)) this[key] = true;
  }
  getAttribute(key) { return this.attributes.get(key); }
  removeAttribute(key) { this.attributes.delete(key); }
  addEventListener(type, handler) {
    this.listeners.set(type, [...(this.listeners.get(type) || []), handler]);
  }
  fire(type, properties = {}) {
    const event = {currentTarget: this, defaultPrevented: false,
      preventDefault() { this.defaultPrevented = true; }, ...properties};
    for (const handler of this.listeners.get(type) || []) handler(event);
    return event;
  }
  append(...children) {
    for (const child of children) {
      if (!(child instanceof Element)) {
        if (child) this.append(new Element("#text", String(child)));
        continue;
      }
      child.remove();
      child.parent = this;
      this.children.push(child);
      if (this.tag === "select" && !this.value) this.value = child.value;
    }
  }
  remove() {
    if (this.parent) {
      this.parent.children = this.parent.children.filter(child => child !== this);
      this.parent = null;
    }
  }
  replaceChildren(...children) {
    for (const child of this.children) child.parent = null;
    this.children = [];
    this.text = "";
    this.append(...children);
  }
  matches(selector) {
    if (selector === "[data-agent-action]:not(:disabled):not([hidden])") {
      return this.attributes.has("data-agent-action") && !this.disabled && !this.hidden;
    }
    if (selector.startsWith("[")) return this.attributes.has(selector.slice(1, -1));
    if (selector.startsWith(".")) return selector.slice(1).split(".").every(name => this.className.split(" ").includes(name));
    return this.tag === selector;
  }
  querySelectorAll(selector) {
    return this.children.flatMap(child => [
      ...(child.matches(selector) ? [child] : []), ...child.querySelectorAll(selector),
    ]);
  }
  querySelector(selector) { return this.querySelectorAll(selector)[0]; }
  closest(selector) { return this.matches(selector) ? this : this.parent?.closest(selector); }
  focus() { document.activeElement = this; }
  getBoundingClientRect() { return {top: 500, bottom: 300}; }
  scrollIntoView() { this.scrolled = true; }
  showModal() { this.open = true; }
  close() { this.open = false; this.fire("close"); }
  select() { this.selected = true; }
  setCustomValidity(value) { this.validationMessage = value; }
  checkValidity() { return !this.validationMessage; }
  reportValidity() { return this.checkValidity(); }
}

const root = new Element("root");
for (const id of ["app", "dialogs", "toasts"]) {
  const node = new Element("div");
  node.setAttribute("id", id);
  root.append(node);
}
const app = root.firstChild;
const dialogs = root.children[1];
const storage = new Map();
const local = new Map();
const adapter = values => ({getItem: key => values.get(key), setItem: (key, value) => values.set(key, value),
  removeItem: key => values.delete(key)});
const document = Object.assign(new EventTarget(), {
  documentElement: new Element("html"),
  createElement: tag => new Element(tag),
  createElementNS: (_, tag) => new Element(tag),
  createTextNode: text => new Element("#text", text),
  getElementById: id => root.querySelectorAll("[id]").find(element => element.id === id),
});
const location = {pathname: "/app", hostname: "panel.example", hash: "#/chat", search: ""};
const history = {replaceState: (_, __, url) => { location.hash = url.includes("#") ? "#" + url.split("#")[1] : ""; }};
Object.assign(globalThis, {Node: Element, document, location, history, sessionStorage: adapter(storage),
  localStorage: adapter(local), matchMedia: () => ({matches: false}), innerHeight: 700});
globalThis.window = Object.assign(new EventTarget(), {location, innerHeight: 700});
Object.defineProperty(globalThis, "navigator", {value: {language: "tr"}});
const flush = async () => {
  for (let i = 0; i < 4; i++) await new Promise(resolve => setImmediate(resolve));
};
const json = (value, status = 200, headers) => new Response(JSON.stringify(value), {status, headers});
const click = (target, label) => {
  const button = target.querySelectorAll("button").find(node => node.textContent.trim() === label);
  assert.ok(button, "Missing button " + label);
  assert.equal(button.disabled, false, label);
  button.fire("click");
};
const stage = new Element("main");
root.append(stage);
const context = {stage, refresh: async () => {}, lock: async () => {}, toast: () => {},
  signal: new AbortController().signal, sessionSignal: new AbortController().signal};
const {t} = await import("./js/i18n.js");
"""


@unittest.skipUnless(shutil.which("node"), "Node.js is required to execute the panel modules")
class PanelUiTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.module_dir = Path(cls.enterClassContext(tempfile.TemporaryDirectory()))
        shutil.copytree(STATIC / "js", cls.module_dir / "js")
        (cls.module_dir / "package.json").write_text('{"type":"module"}', encoding="utf-8")

    def browser(self, scenario):
        result = subprocess.run(
            ["node", "--input-type=module"],
            input=BROWSER + scenario, text=True, cwd=self.module_dir, capture_output=True, timeout=20, check=False,
        )
        self.assertEqual(result.returncode, 0, result.stderr + result.stdout)

    def test_localized_network_proxy_busy_and_pairing_failures(self):
        self.browser(r"""
const {get, unlockPair} = await import("./js/api.js");
globalThis.fetch = async () => { throw new TypeError("Failed to fetch"); };
await assert.rejects(get("/api/work"), {message: t("connectionLost")});
globalThis.fetch = async () => new Response("<html>Bad Gateway</html>", {status: 502});
await assert.rejects(get("/api/work"), {message: t("connectionLost"), status: 502});
globalThis.fetch = async () => json({error: "Panel meşgul.", code: "busy"}, 503, {"Retry-After": "2"});
await assert.rejects(get("/api/work"), {message: "Panel meşgul.", code: "busy", retryAfter: 2, retryable: false});
globalThis.fetch = async (_, options) => {
  assert.equal(JSON.parse(options.body).code, "ABCD-1234");
  return json({error: "Eşleştirme kodunun süresi doldu."}, 401);
};
await assert.rejects(unlockPair("abcd1234"), {message: "Eşleştirme kodunun süresi doldu."});
globalThis.setTimeout = (callback, delay) => {
  assert.equal(delay, 120000);
  queueMicrotask(callback);
};
globalThis.fetch = (_, {signal}) => new Promise((_, reject) => {
  signal.addEventListener("abort", () => reject(signal.reason));
});
await assert.rejects(get("/api/work"), {message: t("requestTimeout")});
""")

    def test_mobile_chat_waits_for_shortcut_and_offers_confirmed_retry(self):
        self.browser(r"""
const {mountChat} = await import("./js/views/chat.js");
const requests = [];
let respond;
globalThis.fetch = async (path, options) => {
  if (path === "/api/chats") return json({chat: {id: "new", title: "Test", messages: []}});
  assert.equal(path, "/api/chats/new/messages");
  requests.push(JSON.parse(options.body));
  return new Promise(resolve => { respond = resolve; });
};
mountChat(context);
const editor = stage.querySelector("textarea");
editor.value = "Birinci satır\nİkinci satır";
editor.fire("input");
assert.equal(editor.fire("keydown", {key: "Enter"}).defaultPrevented, false);
assert.equal(requests.length, 0);
assert.equal(editor.fire("keydown", {key: "Enter", ctrlKey: true}).defaultPrevented, true);
await flush();
assert.match(stage.textContent, /Birinci satır\nİkinci satır/);
assert.match(stage.textContent, /Oksoko çalışıyor/);
assert.equal(location.hash, "#/chat?id=new");
const reloaded = await import("./js/store.js?restore-chat");
assert.equal(reloaded.store.chatId, "new");
assert.equal(reloaded.store.pendingMessages.get("new").request_id, requests[0].request_id);
respond(json({error: "Ajan durdu.", retryable: true}, 502));
await flush();
assert.equal(editor.value, "Birinci satır\nİkinci satır");
assert.match(stage.textContent, /Ajan durdu/);
assert.doesNotMatch(stage.textContent, /Oksoko çalışıyor/);
assert.equal(stage.querySelectorAll("button").some(node => node.textContent === t("chatNewAttempt")), true);
stage.querySelector("form").fire("submit");
await flush();
assert.notEqual(requests[0].request_id, requests[1].request_id);
respond(json({error: "Sonuç belirsiz.", retryable: false}, 409));
await flush();
stage.querySelector("form").fire("submit");
await flush();
assert.equal(requests[1].request_id, requests[2].request_id);
respond(json({chat: {id: "new", title: "Test", messages: [{role: "assistant", text: "Yanıt"}]}}));
await flush();
assert.equal(editor.value, "");
assert.match(stage.textContent, /Yanıt/);
assert.ok(stage.querySelector(".chat-thread").lastElementChild.scrolled);
""")

    def test_work_details_and_native_schedule(self):
        self.browser(r"""
const {mountChat} = await import("./js/views/chat.js");
const job = {id: "work", title: "İş", chat_id: null, status: "failed", mode: "analysis", error: "process_error"};
const past = {id: "past", title: "Geçmiş", chat_id: null, status: "awaiting_approval", mode: "autopilot",
  run_at: "2020-01-01T10:00:00+00:00", approval: {digest: "digest", runs: 1}};
let sent;
globalThis.fetch = async (path, options) => {
  if (path.endsWith("include=attribution")) return json({attribution: [
    {subtask: 0, attempts: [{number: 1, profile: "Codex", status: "failed", error_message: "not_started"}]},
  ]});
  if (path === "/api/work/work") return json({job});
  if (path === "/api/work") {
    sent = JSON.parse(options.body);
    return json({job: {...job, status: "queued"}});
  }
  assert.fail(path);
};
const view = mountChat(context);
view.update({jobs: [job, past, {...job, id: "blocked", title: "Engel", status: "blocked",
  error_detail: "billing_unverified"}]});
assert.match(stage.textContent, new RegExp(t("workMissedSchedule")));
assert.ok(stage.querySelector(".pill.danger"));
assert.ok(stage.textContent.includes(t("agentReason_billing_unverified")));
click(stage, t("workWhyFailed"));
await flush();
assert.ok(dialogs.textContent.includes(t("err_not_started")));
assert.equal(dialogs.querySelectorAll("details").filter(node => node.open).length, 2);
click(stage, t("assignShort"));
const form = stage.querySelector("form");
assert.ok(form.querySelectorAll("button").some(node => node.getAttribute("type") === "submit" &&
  node.textContent === t("assignShort")));
form.fire("submit");
const assign = dialogs.lastElementChild;
assert.ok(assign.textContent.includes(t("workReadOnlyHint")));
const mode = assign.querySelector("select");
mode.value = "autopilot";
mode.fire("change");
assert.ok(assign.textContent.includes(t("workModeHint_autopilot")));
const date = assign.querySelectorAll("input").find(node => node.getAttribute("type") === "datetime-local");
date.value = new Date(Date.now() + 86400000).toISOString().slice(0, 16);
assign.querySelector("textarea").value = "Bir iş";
assign.querySelector("form").fire("submit");
await flush();
assert.equal(sent.run_at, new Date(date.value).toISOString());
""")

    def test_delivery_can_be_rejected_after_confirmation(self):
        self.browser(r"""
const {mountProjects} = await import("./js/views/projects.js");
const project = {id: "p", name: "Bahçe", providers: ["codex"], writable: true};
let deliveries = [{task_id: "written", title: "Bahçeyi düzelt", verified: true, applied: false, file_count: 3, files: [],
  manifest_sha256: "digest", diff_summary: {added: 1, modified: 2, deleted: 0}}];
let refused = true;
const sent = [];
globalThis.fetch = async (path, options) => {
  if (path === "/api/projects") return json({projects: [project]});
  if (path === "/api/projects/p") return json({writable: true, settings: {quota_reserves: {}}, jobs: []});
  if (path.endsWith("/deliverables")) return json({deliverables: deliveries});
  if (path.endsWith("/preview")) return json({manifest_sha256: "digest", unrelated_changed_files: null, lines: [],
    proof: {claims: []}});
  if (path.endsWith("/deliverables/written/discard")) {
    sent.push(JSON.parse(options.body));
    if (refused) return json({error: "Teslimat reddedilemedi."}, 409);
    deliveries = [];
    return json({discarded: true});
  }
  assert.fail(path);
};
const view = mountProjects(context);
await view.refresh();
assert.ok(stage.textContent.includes("Proje işleri"));
click(stage, t("deliverables") + "1");
await flush();
click(stage, t("preview"));
await flush();
const footer = dialogs.querySelector(".delivery-actions");
assert.deepEqual(footer.querySelectorAll("button").map(node => node.textContent), ["Reddet"]);
click(footer, "Reddet");
assert.ok(dialogs.lastElementChild.textContent.includes(t("deliveryRejectPrompt")));
assert.deepEqual(sent, []);
click(dialogs.lastElementChild, "Reddet");
await flush();
assert.deepEqual(sent, [{confirm: true, manifest_sha256: "digest"}]);
assert.ok(dialogs.lastElementChild.textContent.includes("Teslimat reddedilemedi."));
refused = false;
click(dialogs.lastElementChild, "Reddet");
await flush();
assert.equal(sent.length, 2);
await view.refresh();
assert.doesNotMatch(stage.textContent, /Bahçeyi düzelt/);
""")

    def test_project_errors_groups_delivery_and_draft_counter(self):
        self.browser(r"""
const {mountProjects} = await import("./js/views/projects.js");
const {store} = await import("./js/store.js");
const project = {id: "p", name: "Bahçe", providers: ["codex"], writable: true};
const delivery = {task_id: "written", title: "Bahçeyi düzelt", verified: true, file_count: 3, files: [],
  manifest_sha256: "digest", diff_summary: {added: 1, modified: 2, deleted: 0}};
let failing = true;
let applied = false;
let savedSettings;
globalThis.fetch = async (path, options) => {
  if (path === "/api/projects" && failing) throw new TypeError("Load failed");
  if (path === "/api/projects") return json({projects: [project]});
  if (path === "/api/projects/p") return json({writable: true, settings: {quota_reserves: {codex: 20}}, jobs: [
    {id: "failure", title: "Hatalı iş", status: "failed", error: "process_error"},
    {id: "written", title: "Yazma işi", status: "succeeded", scope: "workspace_write"},
    {id: "cancel", title: "İptal edilen iş", status: "canceled"},
  ]});
  if (path.endsWith("/deliverables")) return json({deliverables: [delivery]});
  if (path.endsWith("/trace")) return json({entries: [{kind: "attempt", data: {
    provider: "codex", status: "not_started", error_message: "not_started",
  }}]});
  if (path.endsWith("/preview")) return json({manifest_sha256: "digest", lines: [], proof: {claims: []}});
  if (path.endsWith("/apply")) {
    assert.deepEqual(JSON.parse(options.body), {confirm: true, manifest_sha256: "digest"});
    applied = true;
    return json({});
  }
  if (path.endsWith("/settings")) {
    savedSettings = JSON.parse(options.body);
    return json({settings: {quota_reserves: {}}});
  }
  assert.fail(path);
};
const view = mountProjects(context);
await view.refresh();
assert.ok(stage.textContent.includes(t("connectionLost")));
failing = false;
await view.refresh();
assert.doesNotMatch(stage.textContent, /ulaşılamıyor/);
const sections = stage.querySelectorAll("section").filter(node => node.querySelector("h2"));
const failed = sections.find(node => node.firstChild?.textContent.startsWith(t("failed")));
const done = sections.find(node => node.firstChild?.textContent.startsWith(t("done")));
assert.ok(failed.textContent.includes(t("err_process_error")));
assert.ok(failed.querySelector(".pill.danger"));
assert.ok(done.textContent.includes("İptal edilen iş"));
assert.doesNotMatch(done.textContent, /Hatalı iş/);
click(failed, t("workWhyFailed"));
await flush();
assert.ok(dialogs.textContent.includes(t("err_not_started")));
assert.equal(dialogs.querySelectorAll("details").filter(node => node.open).length, 1);
click(done, t("preview"));
await flush();
assert.ok(dialogs.querySelector(".delivery-actions"));
click(dialogs.lastElementChild, t("apply"));
assert.ok(dialogs.lastElementChild.textContent.includes(t("applyPromptCount", {count: 3, project: "Bahçe"})));
assert.equal(applied, false);
click(dialogs.lastElementChild, t("apply"));
await flush();
assert.equal(applied, true);
click(stage, t("deliverables") + "1");
await flush();
assert.match(stage.textContent, /Bahçeyi düzelt/);
assert.match(stage.textContent, /1 eklendi, 2 değişti, 0 silindi/);
const prompt = stage.querySelector("textarea");
prompt.value = "ş".repeat(2001);
prompt.fire("input");
assert.equal(prompt.value.length, 2001);
assert.equal(prompt.checkValidity(), false);
assert.match(stage.textContent, /2001 \/ 2000 karakter/);
assert.equal(store.drafts.get("project:p"), prompt.value);
const reloaded = await import("./js/store.js?reload");
assert.equal(reloaded.store.projectId, "p");
assert.equal(reloaded.store.drafts.get("project:p"), prompt.value);
const tools = stage.querySelectorAll("details").find(node => node.firstChild?.textContent === t("advanced"));
assert.equal(tools.open, false);
click(tools, t("projectSettings"));
await flush();
const reserve = dialogs.lastElementChild.querySelectorAll("input").find(node => node.value === 20);
reserve.value = "";
dialogs.lastElementChild.querySelector("form").fire("submit");
await flush();
assert.deepEqual(savedSettings.quota_reserves, {codex: null});
""")

    def test_profile_links_routing_plan_and_verification_messages(self):
        self.browser(r"""
const {mountAgents} = await import("./js/views/agents.js");
const profile = {id: "codex-work", label: "İş hesabı", kind: "codex", state: "blocked",
  reason: "not_allowed", admitted: true, routable: false, checkable: true, next_action: "allow_routing",
  blockers: [{code: "not_allowed", text: "Yönlendirme kapalı."}]};
const paid = {...profile, id: "codex-paid", label: "İkinci hesap", reason: "paid_session", next_action: "signin",
  blockers: [{code: "paid_session", text: t("agentReason_paid_session")}]};
const checking = {...profile, id: "claude", label: "Claude", reason: "verification_stale", next_action: "verify"};
const quota = {...checking, id: "codex", label: "Codex", state: "ready", ready: true, next_action: "refresh_quota"};
const agents = [profile, paid, checking, quota];
let planBody;
let mutations = 0;
globalThis.fetch = async (path, options) => {
  if (options.method === "POST") mutations++;
  if (path === "/api/setup/ollama/models") return json({models: []});
  if (path === "/api/onboarding/status") return json({allowed_providers: ["claude"], routing_policy: "AUTO"});
  if (path === "/api/onboarding/plan") {
    planBody = JSON.parse(options.body);
    return json({plan: {blockers: [],
      changes: {allowed_providers: {before: ["claude"], after: planBody.providers},
        routing_policy: {before: "AUTO", after: "AUTO"}}}});
  }
  if (path === "/api/onboarding/verify") return json({providers: [
    {name: JSON.parse(options.body).providers[0], reason: "verification_timeout", admitted: false,
      message: t("agentReason_verification_timeout")},
  ]});
  if (path === "/api/system/doctor") return json({host: {os: "Linux"}, store: {}, tools: {codex: {path: "/private/agent"}},
    providers: [{name: paid.id, reason: "paid_session", installed: true, authenticated: true}],
    provider_guidance: [{name: paid.id, reason: "paid_session", message: t("agentReason_paid_session"),
      next_action: "signin"}]});
  if (path === "/api/agents/signin") {
    assert.equal(JSON.parse(options.body).profile, paid.id);
    return json({state: "completed", code: "billing_unverified", signed_in: true, admitted: false,
      message: "Oturum açıldı. Aboneliğinizi doğrulayın."});
  }
  assert.fail(path);
};
const cards = mountAgents({...context, agents: () => agents});
cards.update({agentError: new Error(t("connectionLost"))});
assert.ok(stage.textContent.includes(t("connectionLost")));
assert.ok(stage.querySelector(".agent-grid").hidden);
location.hash = "#/agents?id=codex-work";
cards.update({agents});
assert.equal(stage.querySelector(".connection-banner").hidden, true);
assert.equal(document.activeElement.closest(".agent-card").id, "agent-codex-work");
location.hash = "#/agents?id=codex-paid";
cards.locationChanged();
assert.equal(document.activeElement.closest(".agent-card").id, "agent-codex-paid");
assert.equal(mutations, 0);
assert.ok(document.activeElement.closest(".agent-card").textContent.includes(t("agentReason_paid_session")));
click(stage, t("diagnostics"));
await flush();
assert.ok(dialogs.textContent.includes(t("agentReason_paid_session")));
const report = dialogs.querySelector("textarea").value;
assert.ok(report.includes(t("agentReason_paid_session")));
assert.doesNotMatch(report, /\/private\/agent/);
click(dialogs, t("close"));
click(document.getElementById("agent-codex-paid"), t("signInOneClick"));
await flush();
assert.ok(dialogs.textContent.includes(t("signInTitle", {name: "Codex · " + paid.label})));
assert.ok(dialogs.textContent.includes(t("diagnosticsSignedInBlocked")));
assert.ok(dialogs.textContent.includes("Aboneliğinizi doğrulayın"));
click(dialogs, t("close"));
click(document.getElementById("agent-codex-work"), t("allowRouting", {name: "Codex · " + profile.label}));
await flush();
assert.deepEqual(planBody, {providers: ["claude", "codex-work"], routing_policy: "AUTO"});
assert.ok(dialogs.textContent.includes(t("reviewPlan")));
assert.ok(dialogs.textContent.includes(profile.label));
click(document.getElementById("agent-claude"), t("verify"));
await flush();
assert.ok(document.getElementById("agent-claude").textContent.includes(t("agentReason_verification_timeout")));
click(document.getElementById("agent-codex"), t("refresh"));
await flush();
assert.ok(document.getElementById("agent-codex").textContent.includes(t("agentReason_verification_timeout")));
""")

    def test_agents_view_updates_the_codex_quota_conflict_banner(self):
        self.browser(r"""
const {applyPreferences} = await import("./js/i18n.js");
const {mountAgents} = await import("./js/views/agents.js");
for (const lang of ["en", "tr"]) {
  applyPreferences({lang});
  stage.replaceChildren();
  const view = mountAgents(context);
  const section = stage.querySelector("section");
  const [clock, banner] = section.querySelectorAll("p").filter(node =>
    node.parent === section && node.matches(".muted"));
  assert.equal(clock.textContent, t("clockSkew"));
  assert.equal(banner.hidden, true);
  assert.equal(banner.textContent, "");

  for (const [conflict, seatScopeUnverified, key] of [
    [true, false, "codexQuotaConflict"],
    [true, true, "codexQuotaSeatScopeUnverified"],
    [false, true, "codexQuotaSeatScopeUnverified"],
    [false, false, ""],
  ]) {
    view.update({agents: [], codexQuotaConflict: conflict, codexQuotaSeatScopeUnverified: seatScopeUnverified});
    assert.equal(banner.hidden, !key);
    assert.equal(banner.textContent, key ? t(key) : "");
  }
}
""")

    def test_sign_in_offers_routing_only_when_the_profile_is_not_allowed(self):
        self.browser(r"""
const {applyPreferences} = await import("./js/i18n.js");
const {mountAgents} = await import("./js/views/agents.js");
const profile = {id: "codex-work", kind: "codex", state: "blocked", admitted: true,
  routable: false, reason: "not_allowed", next_action: "allow_routing"};
let flow;
globalThis.fetch = async (path, options) => {
  if (path === "/api/agents/profiles/create-clean") {
    assert.deepEqual(JSON.parse(options.body), {provider: "codex", name: profile.id});
    return json({name: profile.id});
  }
  if (path === "/api/agents/signin") {
    assert.deepEqual(JSON.parse(options.body), {provider: "codex", profile: profile.id});
    return json({state: "pending", flow_id: "fixture"});
  }
  if (path === "/api/agents/signin/fixture") {
    return json(flow);
  }
  assert.fail(path);
};
for (const [lang, code, message] of [
  ["en", "not_allowed", "Signed in. Allow routing to use this profile."],
  ["tr", "not_allowed", "Oturum açıldı. Bu profili kullanmak için yönlendirmeye izin verin."],
  ["en", "paid_session", "This session uses paid billing. Sign in with a subscription account and verify again."],
]) {
  applyPreferences({lang});
  const needsRouting = code === "not_allowed";
  flow = {state: "completed", code, signed_in: true, admitted: false,
    message: t(needsRouting ? "signInNotVerified" : "agentReason_paid_session")};
  location.hash = "#/agents";
  stage.replaceChildren();
  const view = mountAgents({...context, refresh: async () => view.update({agents: [profile]})});
  click(stage, t("addAccount"));
  const accountDialog = dialogs.lastElementChild;
  accountDialog.querySelector("input").value = profile.id;
  accountDialog.querySelector("form").fire("submit");
  await flush();
  const signIn = dialogs.lastElementChild;
  const status = signIn.querySelectorAll("p").find(node => node.getAttribute("role") === "status");
  assert.equal(status.textContent, message);
  const action = signIn.querySelector("a");
  assert.equal(action.textContent, t(needsRouting ? "openRoutingProfile" : "openAgents"));
  assert.equal(action.hidden, false);
  assert.equal(action.href, "#/agents?id=codex-work");
  action.fire("click");
  assert.equal(signIn.open, false);
  location.hash = action.href;
  view.locationChanged();
  assert.equal(document.activeElement.textContent, t("allowRouting", {name: "Codex · work"}));
}
""")

    def test_setup_and_installer_expose_the_next_step(self):
        self.browser(r"""
const {showSetup} = await import("./js/components/setup-modal.js");
const {installCli} = await import("./js/views/agents.js");
const seen = [];
const plan = {method: "npm", command: "npm install fixture", state: "running"};
const setup = {next_step: "providers", steps: {system: true}, system: {},
  providers: [{id: "codex", checkable: true, detected: true, authenticated: false}], optional_providers: []};
let discovered = false;
globalThis.fetch = async (path) => {
  seen.push(path);
  if (path === "/api/agents/codex/install") return json({state: "succeeded"});
  if (path === "/api/agents/status") return json({agents: [{id: "codex",
    state: discovered ? "sign_in" : "missing", checkable: discovered}]});
  if (path === "/api/onboarding/verify") return json({providers: [
    {name: "codex", message: "Önce oturum açın."},
  ]});
  if (path === "/api/setup/providers") return json({...setup, verification: [
    {name: "codex", message: t("agentReason_verification_timeout")},
  ]});
  assert.fail(path);
};
showSetup(context, setup);
const dialog = dialogs.lastElementChild;
assert.equal(dialog.querySelectorAll("input").length, 3);
assert.deepEqual(seen, []);
const client = dialog.querySelector("input");
client.checked = true;
client.fire("change");
click(dialog, t("continue"));
assert.ok(dialog.textContent.includes(t("setupSignInFirst")));
assert.match(dialog.querySelector("option").textContent, /Codex/);
assert.equal(dialog.querySelector("a").getAttribute("href"), "#/agents?id=codex");
click(dialog, t("verify"));
await flush();
assert.ok(dialog.textContent.includes(t("agentReason_verification_timeout")));
click(dialog, t("close"));
installCli(context, {kind: "codex", id: "codex", install: plan});
await flush();
assert.ok(dialogs.textContent.includes(t("installNotStartable", {name: "Codex"})));
assert.ok(!seen.includes("/api/onboarding/verify"));
click(dialogs, t("close"));
discovered = true;
installCli(context, {kind: "codex", id: "codex", install: plan});
await flush();
assert.ok(dialogs.textContent.includes(t("install_succeeded")));
assert.ok(!seen.includes("/api/onboarding/verify"));
click(dialogs, t("verify"));
await flush();
assert.ok(dialogs.textContent.includes("Önce oturum açın."));
assert.ok(seen.lastIndexOf("/api/agents/status") < seen.lastIndexOf("/api/onboarding/verify"));
""")

    def test_device_code_is_distinct_from_sign_in_outcome(self):
        self.browser(r"""
const {mountAgents} = await import("./js/views/agents.js");
const codex = {id: "codex", kind: "codex", state: "sign_in", next_action: "signin", checkable: true};
const flow = {state: "pending", code: "pending", flow_id: "fixture", url: "https://auth.openai.com/device"};
let includeCode = false;
let poll;
globalThis.setTimeout = (callback, delay) => {
  if (delay === 1600) poll = callback;
  return 0;
};
globalThis.fetch = async (path, options) => {
  if (path === "/api/setup/ollama/models") return json({models: []});
  if (path === "/api/agents/signin" && options.method === "POST") return json(flow);
  if (path === "/api/agents/signin/fixture" && options.method === "GET") {
    return json(includeCode ? {...flow, device_code: "ABCD-1234"} : flow);
  }
  assert.fail(path);
};
mountAgents(context).update({agents: [codex]});
click(stage, t("signInOneClick"));
await flush();
assert.equal(dialogs.querySelector("code"), undefined);
assert.ok(dialogs.textContent.includes(t("signInHostCode")));
assert.equal(dialogs.querySelector("form").hidden, true);
includeCode = true;
await poll();
assert.equal(dialogs.querySelector("code").textContent, "ABCD-1234");
assert.ok(dialogs.textContent.includes(t("signInDeviceSteps")));
assert.equal(dialogs.querySelector("form").hidden, true);
""")

    def test_advanced_settings_disclosure_preserves_tab_links(self):
        self.browser(r"""
const {mountSettings} = await import("./js/views/settings.js");
const {applyPreferences} = await import("./js/i18n.js");
location.hash = "#/settings";
mountSettings(context);
const advanced = stage.querySelector("details");
assert.ok(advanced && !advanced.open);
assert.ok(advanced.querySelectorAll("button").some(node => node.textContent === t("journal")));
applyPreferences({mode: "expert"});
const expert = new Element("main");
root.append(expert);
mountSettings({...context, stage: expert});
assert.equal(expert.querySelector("details"), undefined);
assert.ok(expert.querySelectorAll("button").some(node => node.textContent === t("journal")));
""")

    def test_panel_relock_clears_draft_and_unlock_keeps_invalid_code(self):
        self.browser(r"""
let paired = false;
let expired = false;
let rejected = false;
globalThis.fetch = async (path) => {
  if (path === "/api/auth/session") return json({error: "Kilitli"}, 401);
  if (path === "/api/access/pair") {
    if (!rejected) {
      rejected = true;
      return json({error: "Kodun süresi doldu."}, 401);
    }
    paired = true;
    return json({csrf_token: "fixture"});
  }
  if (path === "/api/ui/preferences") return json({lang: "tr", mode: "simple"});
  if (path === "/api/auth/logout") return json({logged_out: true});
  if (path === "/api/work") return expired ? json({error: "Kilitli"}, 401) : json({jobs: []});
  if (path === "/api/projects") return json({projects: []});
  if (path === "/api/agents/status") return json({agents: []});
  if (path === "/api/chats") return json({chats: []});
  if (path === "/api/setup/status") return json({ready: true});
  if (path === "/api/telegram/status") return json({configured: false});
  if (path === "/api/settings/runtime") return json({auto_failover: false});
  assert.fail(path);
};
await import("./js/app.js");
await flush();
const code = app.querySelector("input");
code.value = "ABCD-1234";
app.querySelector("form").fire("submit");
await flush();
assert.equal(code.value, "ABCD-1234");
assert.ok(app.textContent.includes("Kodun süresi doldu."));
app.querySelector("form").fire("submit");
await flush();
assert.equal(paired, true);
let editor = app.querySelector("textarea");
editor.value = "Taslak";
editor.fire("input");
expired = true;
window.dispatchEvent(new Event("hashchange"));
await flush();
assert.ok(app.textContent.includes(t("sessionExpired")));
assert.deepEqual(JSON.parse(storage.get("oksoko.drafts")), []);
expired = false;
app.querySelector("input").value = code.value;
app.querySelector("form").fire("submit");
await flush();
assert.equal(app.querySelector("textarea").value, "");
location.hash = "#/settings";
window.dispatchEvent(new Event("hashchange"));
await flush();
click(app, t("lock"));
await flush();
assert.deepEqual(JSON.parse(storage.get("oksoko.drafts")), []);
process.exit(0);
""")

    def test_relock_clears_prompt_but_reuses_the_unconfirmed_request_id(self):
        self.browser(r"""
location.hash = "#/chat?id=existing";
const chat = {id: "existing", title: "Fixture", messages: []};
const dispatched = new Set();
const keys = [];
let first = true;
globalThis.fetch = async (path, options) => {
  if (path === "/api/auth/session" || path === "/api/access/pair") return json({csrf_token: "fixture"});
  if (path === "/api/ui/preferences") return json({lang: "tr", mode: "simple"});
  if (path === "/api/projects") return json({projects: []});
  if (path === "/api/agents/status") return json({agents: []});
  if (path === "/api/setup/status") return json({ready: true});
  if (path === "/api/telegram/status") return json({configured: false});
  if (path === "/api/settings/runtime") return json({auto_failover: false});
  if (path === "/api/work") return json({jobs: []});
  if (path === "/api/chats") return json({chats: [chat]});
  if (path === "/api/chats/existing") return json({chat});
  if (path === "/api/chats/existing/messages") {
    const {request_id} = JSON.parse(options.body);
    keys.push(request_id);
    dispatched.add(request_id);
    if (first) {
      first = false;
      return json({error: "Kilitli"}, 401);
    }
    return json({chat});
  }
  assert.fail(path);
};
async function send() {
  const editor = app.querySelector("textarea");
  editor.value = "Disposable prompt before relock";
  editor.fire("input");
  app.querySelector("form").fire("submit");
  for (let count = 0; count < 20; count++) await flush();
}
await import("./js/app.js");
await flush();
await send();
assert.equal(keys.length, 1);
assert.equal(app.querySelector("textarea"), undefined);
assert.deepEqual(JSON.parse(storage.get("oksoko.pendingMessages")), []);
assert.deepEqual(JSON.parse(storage.get("oksoko.drafts")), []);
assert.ok(!(storage.get("oksoko.chatReceipts") || "").includes("Disposable prompt"));
app.querySelector("input").value = "ABCD-1234";
app.querySelector("form").fire("submit");
await flush();
location.hash = "#/chat?id=existing";
window.dispatchEvent(new Event("hashchange"));
await flush();
await send();
assert.equal(keys.length, 2);
assert.equal(keys[0], keys[1]);
assert.equal(dispatched.size, 1);
assert.deepEqual(JSON.parse(storage.get("oksoko.chatReceipts")), []);
process.exit(0);
""")

    def test_relock_resumes_the_chat_created_by_an_interrupted_first_message(self):
        self.browser(r"""
const chats = new Map();
const sent = [];
const created = [];
const requested = [];
let creation = 0;
let lostReply = false;
let lostRequest = false;
let beforeCreation = null;
let failure = 401;
const receipts = () => JSON.parse(storage.get("oksoko.chatReceipts"));
globalThis.fetch = async (url, options) => {
  const path = url.split("?")[0];
  if (path === "/api/auth/session" || path === "/api/access/pair") return json({csrf_token: "fixture"});
  if (path === "/api/ui/preferences") return json({lang: "tr", mode: "simple"});
  if (path === "/api/projects") return json({projects: []});
  if (path === "/api/agents/status") return json({agents: []});
  if (path === "/api/setup/status") return json({ready: true});
  if (path === "/api/telegram/status") return json({configured: false});
  if (path === "/api/settings/runtime") return json({auto_failover: false});
  if (path === "/api/work") return json({jobs: []});
  if (path === "/api/chats" && options?.method === "POST") {
    const {chat_id: id} = JSON.parse(options.body);
    if (creation) return json({error: "Hata"}, creation);
    requested.push(id);
    await beforeCreation?.();
    if (lostRequest) throw new TypeError("network");
    if (!chats.has(id)) {
      created.push(id);
      chats.set(id, {id, title: "Fixture", messages: []});
    }
    if (lostReply) throw new TypeError("network");
    return json({chat: chats.get(id)});
  }
  if (path === "/api/chats") return json({chats: [...chats.values()]});
  const id = path.split("/")[3];
  if (path === "/api/chats/" + id) return chats.has(id) ? json({chat: chats.get(id)}) : json({error: "Yok"}, 404);
  if (path === "/api/chats/" + id + "/messages") {
    sent.push([id, JSON.parse(options.body).request_id]);
    if (failure) return json({error: "Kilitli"}, failure);
    return json({chat: chats.get(id)});
  }
  assert.fail(path);
};
const settle = async () => { for (let count = 0; count < 20; count++) await flush(); };
async function send(text) {
  const editor = app.querySelector("textarea");
  editor.value = text;
  editor.fire("input");
  app.querySelector("form").fire("submit");
  await settle();
}
async function unlock() {
  app.querySelector("input").value = "ABCD-1234";
  app.querySelector("form").fire("submit");
  await settle();
  assert.equal(location.hash, "#/chat");
}
const {store} = await import("./js/store.js");
await import("./js/app.js");
await flush();
await send("Disposable first message");
assert.equal(app.querySelector("textarea"), undefined);
assert.ok(!storage.get("oksoko.chatReceipts").includes("Disposable"));
await unlock();
failure = 0;
await send("Disposable first message");
assert.equal(created.length, 1);
assert.match(created[0], /^[0-9a-f]{32}$/);
assert.deepEqual(sent[1], sent[0]);
assert.equal(location.hash, "#/chat?id=" + created[0]);
assert.deepEqual(receipts(), []);

// A different message starts its own chat. A chat that is gone is created again under its ID.
app.querySelectorAll("button").find(node => node.getAttribute("aria-label") === t("newChat")).fire("click");
await settle();
failure = 401;
await send("Second message");
await unlock();
failure = 0;
await send("Another message");
assert.equal(created.length, 3);
const fresh = async () => {
  app.querySelectorAll("button").find(node => node.getAttribute("aria-label") === t("newChat")).fire("click");
  await settle();
};
await fresh();
failure = 401;
await send("Fifth message");
await unlock();
failure = 0;
chats.delete(created[3]);
await send("Fifth message");
assert.equal(created.length, 5);
assert.equal(created[4], created[3]);
assert.deepEqual(sent.at(-1), sent.at(-2));

// A new chat that the owner asks for is not an interrupted one, although it starts with the same words.
await fresh();
await send("Second message");
assert.equal(created.length, 6);
assert.notEqual(created[5], created[1]);

// Neither is one that starts after the owner has seen the answer of the interrupted one.
await fresh();
failure = 502;
await send("Sixth message");
assert.equal(created.length, 7);
assert.equal(receipts().filter(([, receipt]) => receipt.startsChat).length, 1);
chats.get(created[6]).messages.push({role: "user", text: "Sixth message"}, {role: "assistant", text: "Answer"});
location.hash = "#/settings";
window.dispatchEvent(new Event("hashchange"));
await settle();
location.hash = "#/chat?id=" + created[6];
window.dispatchEvent(new Event("hashchange"));
await settle();
assert.equal(receipts().filter(([, receipt]) => receipt.startsChat).length, 0);
failure = 0;

// A lost reply to the creation itself leads back to the chat that the server created.
await fresh();
lostReply = true;
const before = receipts().length;
await send("Third message");
assert.equal(created.length, 8);
assert.equal(receipts().length, before + 1);
lostReply = false;
await send("Third message");
assert.equal(created.length, 8);
assert.equal(sent.at(-1)[0], created[7]);
assert.equal(receipts().length, before);

// A request that can still arrive is repeated with the same ID, never with a second one.
await fresh();
lostRequest = true;
await send("Delayed message");
lostRequest = false;
await send("Delayed message");
assert.equal(requested.at(-1), requested.at(-2));
assert.equal(created.length, 9);
assert.equal(receipts().length, before);

// A refused creation leaves nothing to find.
await fresh();
creation = 409;
await send("Fourth message");
assert.deepEqual([created.length, receipts().length], [9, before]);
creation = 0;

// The repeated creation can return a chat that already has its answer. The owner sees it, so that ends too,
// also if the repeated message fails again.
await fresh();
failure = 401;
await send("Seventh message");
chats.get(created[9]).messages.push({role: "user", text: "Seventh message"}, {role: "assistant", text: "Answer"});
await unlock();
failure = 502;
assert.equal(receipts().filter(([, receipt]) => receipt.startsChat).length, 1);
await send("Seventh message");
assert.equal(created.length, 10);
assert.deepEqual(sent.at(-1), sent.at(-2));
assert.equal(receipts().filter(([, receipt]) => receipt.startsChat).length, 0);

// It ends as well if the owner has opened another view before the reply arrives.
await fresh();
failure = 401;
await send("Eighth message");
chats.get(created[10]).messages.push({role: "user", text: "Eighth message"}, {role: "assistant", text: "Answer"});
await unlock();
failure = 502;
assert.equal(receipts().filter(([, receipt]) => receipt.startsChat).length, 1);
beforeCreation = async () => {
  location.hash = "#/settings";
  window.dispatchEvent(new Event("hashchange"));
};
await send("Eighth message");
beforeCreation = null;
assert.equal(created.length, 11);
assert.deepEqual(sent.at(-1), sent.at(-2));
assert.equal(receipts().filter(([, receipt]) => receipt.startsChat).length, 0);

// Opening the interrupted chat ends it too, also if its first message never arrived. The message keeps its
// request ID there, and an empty composer starts a chat of its own.
const visit = async hash => {
  location.hash = hash;
  window.dispatchEvent(new Event("hashchange"));
  await settle();
};
for (const [text, from] of [["Ninth message", "#/chat"], ["Tenth message", "#/settings"], ["Last message", null]]) {
  await visit("#/chat");
  await fresh();
  failure = 401;
  await send(text);
  const [id, count] = [created.at(-1), created.length];
  assert.equal(receipts().filter(([, receipt]) => receipt.startsChat).length, 1);
  failure = 0;
  if (from) {
    await unlock();
    await visit(from);
    await visit("#/chat?id=" + id);
  } else {
    // The page is loaded with the address of the chat, so nothing is left to change.
    location.hash = "#/chat?id=" + id;
    store.chatId = id;
    app.querySelector("input").value = "ABCD-1234";
    app.querySelector("form").fire("submit");
    await settle();
  }
  assert.equal(receipts().filter(([, receipt]) => receipt.startsChat).length, 0);
  await visit("#/chat");
  await send(text);
  assert.equal(created.length, count + 1);
  assert.notEqual(created.at(-1), id);
  await visit("#/chat?id=" + id);
  await send(text);
  assert.equal(created.length, count + 1);
  assert.deepEqual(sent.at(-1), sent.at(-3));
}

// A new chat in one workspace says nothing about an interrupted one in another.
const interrupted = () => receipts().filter(([, receipt]) => receipt.startsChat).map(([id]) => id);
for (const [id, scope] of [["a", {}], ["b", {workspace_id: "first"}], ["c", {workspace_id: "second"}]])
  store.chatReceipts.set(id, {request_id: id, digest: id, scope, startsChat: true});
for (const [workspace, left] of [["second", ["a", "b"]], ["", ["b"]], ["first", []]]) {
  await visit("#/chat" + (workspace && "?workspace=" + workspace));
  await fresh();
  assert.deepEqual(interrupted(), left);
}
process.exit(0);
""")

    def test_refused_work_gets_a_new_request_id_and_an_unconfirmed_one_keeps_it(self):
        self.browser(r"""
const {mountChat} = await import("./js/views/chat.js");
const replies = [[409, "Önceki istek farklı"], [502, "Sonuç belirsiz"], [200]];
const ids = [];
globalThis.fetch = async (path, options) => {
  assert.equal(path, "/api/work");
  ids.push(JSON.parse(options.body).request_id);
  const [status, error] = replies.shift();
  return status === 200 ? json({job: {id: "work", title: "İş", chat_id: "chat", status: "queued", mode: "analysis"}})
    : json({error}, status);
};
mountChat(context);
click(stage, t("assignShort"));
stage.querySelector("form").fire("submit");
const dialog = dialogs.lastElementChild;
dialog.querySelector("textarea").value = "Aynı iş";
for (let attempt = 0; attempt < 3; attempt++) {
  dialog.querySelector("form").fire("submit");
  for (let count = 0; count < 5; count++) await flush();
  assert.equal(JSON.parse(storage.get("oksoko.chatReceipts")).length, attempt === 1 ? 1 : 0);
}
assert.equal(ids.length, 3);
assert.notEqual(ids[0], ids[1]);
assert.equal(ids[1], ids[2]);
""")

    def test_polling_backs_off_and_slow_endpoints_stay_on_own_cadence(self):
        self.browser(r"""
let now = 100000;
let serial = 0;
const timers = new Map();
Date.now = () => now;
globalThis.setTimeout = (callback, delay) => {
  const id = ++serial;
  timers.set(id, {at: now + delay, callback});
  return id;
};
globalThis.clearTimeout = id => timers.delete(id);
const advance = async delta => {
  const end = now + delta;
  while (true) {
    const next = [...timers.entries()].sort((a, b) => a[1].at - b[1].at)[0];
    if (!next || next[1].at > end) break;
    now = next[1].at;
    timers.delete(next[0]);
    next[1].callback();
    await flush();
  }
  now = end;
};
const calls = new Map();
globalThis.fetch = async path => {
  calls.set(path, (calls.get(path) || 0) + 1);
  if (path === "/api/auth/session") return json({csrf_token: "fixture"});
  if (path === "/api/ui/preferences") return json({lang: "tr", mode: "simple"});
  if (path === "/api/auth/logout") return json({error: "Panel meşgul.", code: "busy"}, 503);
  if (path === "/api/work") return json({jobs: [{id: "work", status: "running", mode: "analysis", title: "İş"}]});
  if (path === "/api/projects") return json({projects: []});
  if (path === "/api/agents/status") {
    if (calls.get(path) === 1) throw new TypeError("offline");
    return json({agents: []});
  }
  if (path === "/api/chats") return json({chats: []});
  if (path === "/api/setup/status") return json({ready: true});
  if (path === "/api/telegram/status") return json({configured: false});
  if (path === "/api/settings/runtime") return json({error: "Unavailable"}, 503);
  assert.fail(path);
};
await import("./js/app.js");
await flush();
assert.ok(app.textContent.includes(t("autoHandoffUnknown")));
assert.equal(app.querySelector(".connection-banner").hidden, false);
const lock = app.querySelectorAll("button").find(node => node.textContent === t("lock"));
lock.fire("click");
await flush();
const toast = document.getElementById("toasts").querySelector(".toast.error");
assert.equal(toast.querySelector("span").getAttribute("role"), "alert");
await advance(60000);
assert.ok(toast.isConnected);
click(toast, t("close"));
assert.equal(toast.isConnected, false);
assert.equal(calls.get("/api/work"), 25);
for (const path of ["/api/agents/status", "/api/chats", "/api/settings/runtime"]) assert.equal(calls.get(path), 3);
assert.equal(app.querySelector(".connection-banner").hidden, true);
await advance(60000);
assert.equal(calls.get("/api/work"), 49);
await advance(20000);
assert.equal(calls.get("/api/work"), 51);
""")

    def test_mobile_css_and_catalog_cover_visible_statuses(self):
        css = (STATIC / "css/components.css").read_text(encoding="utf-8")
        self.assertRegex(css, r"(?s)@media \(max-width: 639px\).*textarea \{ font-size: 1rem;")
        self.assertIn(".segmented button, .button.compact, .lang-toggle button { min-height: 2.75rem; }", css)
        statuses = [status.value for status in TaskStatus]
        self.browser(f"""
const {{applyPreferences, hasTranslation, percentLabel}} = await import("./js/i18n.js");
assert.equal(t(undefined), "");
for (const status of {statuses!r}.concat(["queued", "starting", "awaiting_approval", "scheduled",
    "canceling", "interrupted", "not_started", "launch_uncertain"])) {{
  assert.ok(hasTranslation(status), status);
  applyPreferences({{lang: "tr"}});
  const turkish = t(status);
  applyPreferences({{lang: "en"}});
  assert.notEqual(t(status), turkish, status);
}}
assert.equal(percentLabel(78), "78%");
applyPreferences({{lang: "tr"}});
assert.equal(percentLabel(78), "%78");
""")
