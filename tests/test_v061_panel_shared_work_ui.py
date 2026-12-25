"""Deterministic offline checks for Shared Work's panel routes and composer."""

from __future__ import annotations

import base64
import json
import os
import re
import shutil
import subprocess
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
from urllib.parse import urlencode

if __package__:
    from . import test_web_conversations as web_fixture
else:
    import test_web_conversations as web_fixture

from oksoko.adapters.fake import FakeAdapter, FakeScriptStep
from oksoko.adapters.registry import AdapterRegistry
from oksoko.config import GlobalConfig, resolve_paths
from oksoko.conversation import ConversationService
from oksoko.core import OksokoEngine
from oksoko.models import Availability, QuotaSnapshot, QuotaWindow
from oksoko.ui.assets import load_asset
from oksoko.work import WorkService
from oksoko.work_execution import MODES

STATIC = Path(__file__).resolve().parents[1] / "src" / "oksoko" / "ui" / "static"
NOW = datetime(2040, 1, 2, 10, tzinfo=timezone.utc)
WORK = "/api/work"
CHATS = "/api/chats"


class SharedWorkRoutesTests(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.folders = root / "projects"
        self.folder = self.folders / "fixture"
        self.folder.mkdir(parents=True)
        self.enterContext(patch.dict(os.environ, {"OKSOKO_WEB_PROJECT_ROOT": str(self.folders)}))
        self.clock = self.enterContext(patch("oksoko.work.datetime", wraps=datetime))
        self.clock.now.return_value = NOW
        self.approval_clock = self.enterContext(patch("oksoko.conversation.datetime", wraps=datetime))
        self.approval_clock.now.return_value = NOW

        def answer(request, _):
            steps = {"steps": ["Compare scope", "Compare assumptions"]}
            return FakeScriptStep(stdout=json.dumps(steps) if request.working_dir.name == "plan" else "Fixture result")

        self.adapters = [FakeAdapter(f"fixture-{index}", dynamic_handler=answer) for index in range(5)]
        self.engine = OksokoEngine(
            paths=resolve_paths(root / "state"),
            config=GlobalConfig(allowed_providers=[adapter.name for adapter in self.adapters], max_retries=0),
            registry=AdapterRegistry(self.adapters),
        )
        conversations = ConversationService(self.engine)
        self.work = WorkService(conversations, start=False)
        self.addCleanup(self.work.close)
        self.server = SimpleNamespace(host="127.0.0.1:3100", origin="http://127.0.0.1:3100",
                                      token="a" * 64, conversations=conversations, work=self.work)
        self.sequence = 0

    def request(self, method, path, expected, body=None):
        status, data = web_fixture.WebConversationsTests.history_request(self.server, method, path, body)
        self.assertEqual(status, expected, data)
        return data

    def submit(self, mode="analysis", *, chat_id=None, expected=202, **fields):
        self.sequence += 1
        response = self.request("POST", f"{CHATS}/{chat_id}/work" if chat_id else WORK, expected, {
            "mode": mode, "text": "Compare two approaches", "request_id": f"job-{self.sequence}", **fields,
        })
        return response.get("job")

    def test_all_workflow_modes_and_candidate_counts(self):
        for mode in sorted(MODES):
            with self.subTest(mode=mode):
                fields = {"run_at": "2040-01-02T14:00:00+03:00"} if mode == "autopilot" else {}
                job = self.submit(mode, **fields)
                self.assertEqual(job["mode"], mode)
                self.assertEqual(job["status"], "awaiting_approval" if fields else "queued")
                self.assertEqual(self.request("GET", f"{WORK}/{job['id']}", 200)["job"]["chat_id"], job["chat_id"])
        for count in (2, 3, 4):
            with self.subTest(count=count):
                self.assertEqual(self.submit("tournament", candidate_count=count)["candidate_count"], count)
        for count in (1, 5, "3", True):
            with self.subTest(invalid_count=count):
                self.submit("tournament", candidate_count=count, expected=400)
        self.submit("analysis", candidate_count=3, expected=400)
        self.assertEqual(len(self.request("GET", WORK, 200)["jobs"]), len(MODES) + 3)
        self.assertTrue(all(not adapter.calls for adapter in self.adapters))

    def test_schedule_preview_approval_cancel_and_resume(self):
        self.submit("autopilot", run_at="2040-01-02T11:00:00", expected=400)
        job = self.submit("autopilot", run_at="2040-01-02T14:00:00+03:00")
        path = f"{WORK}/{job['id']}"
        self.assertEqual(job["run_at"], "2040-01-02T11:00:00Z")
        preview = self.request("GET", path, 200)["job"]["approval"]
        self.assertEqual((preview["scope"], preview["runs"]), ("read_only", 1))
        self.assertIsNone(self.work._claim())
        self.request("POST", path + "/approve", 409, {"digest": "b" * 64})
        scheduled = self.request("POST", path + "/approve", 200, {"digest": preview["digest"]})["job"]
        self.assertEqual((scheduled["status"], scheduled["approval"]), ("scheduled", None))
        self.request("POST", path + "/approve", 409, {"digest": preview["digest"]})
        self.assertEqual(self.request("POST", path + "/cancel", 200, {})["job"]["status"], "canceled")
        self.request("POST", path + "/resume", 409, {})

        paused = self.submit()
        with self.work.conversations._database() as db:
            db.execute("UPDATE panel_work SET status = 'paused_quota', error = 'fixture' WHERE id = ?", (paused["id"],))
        resumed = self.request("POST", f"{WORK}/{paused['id']}/resume", 200, {})["job"]
        self.assertEqual((resumed["status"], resumed["error"]), ("queued", None))

        expired = self.submit("autopilot", run_at="2040-01-02T11:00:00Z")
        self.approval_clock.now.return_value = NOW + timedelta(hours=2)
        self.request("POST", f"{WORK}/{expired['id']}/approve", 409, {"digest": expired["approval"]["digest"]})

    def test_detail_attribution_review_and_telegram_confirmation(self):
        chat = self.request("POST", CHATS, 201, {})["chat"]
        job = self.submit(chat_id=chat["id"])
        claimed = self.work._claim()
        self.assertEqual(claimed["id"], job["id"])
        self.work._run(claimed)

        for adapter in self.adapters:
            self.engine.store.save_quota_snapshot(QuotaSnapshot(
                adapter.name, Availability.AVAILABLE, observed_at=NOW.isoformat(),
                windows=(QuotaWindow("fixture window", remaining_pct=42,
                                     reset_at=(NOW + timedelta(hours=1)).isoformat()),),
            ))

        path = f"{WORK}/{job['id']}"
        complete = self.request("GET", path, 200)["job"]
        self.assertEqual((complete["status"], complete["chat_id"]), ("succeeded", chat["id"]))
        rows = self.request("GET", path + "?include=attribution", 200)["attribution"]
        self.assertEqual([row["subtask"] for row in rows], [0, 1, 2])
        for row in rows:
            attempt, = row["attempts"]
            self.assertEqual(attempt["number"], 1)
            quota, = row["account_quota"]
            self.assertEqual(quota["observed_at"], NOW.isoformat())
            self.assertEqual(quota["windows"][0]["remaining_pct"], 42)
        self.assertIn("account_quota_observations", complete["who_did_the_work"][0]["attempts"][0])

        review = {"digest": complete["review"]["digest"], "passed": False}
        self.request("POST", path + "/review", 409, {**review, "digest": "b" * 64})
        self.assertEqual(self.request("POST", path + "/review", 200, review)["job"]["review"]["passed"], 0)
        self.request("POST", path + "/review", 409, review)

        config = SimpleNamespace(token="synthetic-telegram", allowed_user_id=101)
        with patch("oksoko.work.load_telegram_config", return_value=config), patch("oksoko.work.TelegramAPI") as client:
            preview = self.request("POST", path + "/share", 200, {})["share"]
            self.assertIn("101", preview["destination"])
            self.assertEqual(preview["message"], complete["title"] + "\n\n" + complete["result"])
            self.request("POST", path + "/share/confirm", 409, {"digest": "b" * 64})
            client.assert_not_called()
            sent = self.request("POST", path + "/share/confirm", 200, {"digest": preview["digest"]})
            self.assertEqual(sent["job"]["share_state"], "sent")
            client.return_value.call.assert_called_once_with("sendMessage", chat_id=101, text=preview["message"])
            self.request("POST", path + "/share/confirm", 409, {"digest": preview["digest"]})

    def test_folder_attachment_and_workspace_scope(self):
        result = self.request("GET", WORK + "/folders?parent=", 200)
        self.assertIn("fixture", {folder["path"] for folder in result["folders"]})
        attachment = {"name": "notes.md", "text": "Supporting evidence"}
        job = self.submit(folder="fixture", attachment=attachment)
        self.assertEqual((job["folder"], job["attachment"]), ("fixture", {"name": "notes.md"}))
        self.submit(attachment={"name": "oversize.txt", "text": "é" * 10_001}, expected=413)
        logo = STATIC.parents[1] / "assets" / "oksoko-symbol-transparent.png"
        image = self.submit(attachment={"name": "sample.png", "media_type": "image/png",
                                        "data": base64.b64encode(logo.read_bytes()).decode("ascii")})
        self.assertEqual(image["attachment"], {"name": "sample.png"})

        project = self.engine.init_project(self.folder)
        query = "?" + urlencode({"workspace_id": project.project_id})
        chat = self.request("POST", CHATS, 201, {"workspace_id": project.project_id})["chat"]
        self.assertEqual(chat["workspace_id"], project.project_id)
        self.assertEqual([item["id"] for item in self.request("GET", CHATS + query, 200)["chats"]], [chat["id"]])
        self.assertNotIn(chat["id"], {item["id"] for item in self.request("GET", CHATS, 200)["chats"]})
        self.assertEqual(self.request("GET", f"{CHATS}/{chat['id']}{query}", 200)["chat"], chat)
        self.submit(chat_id=chat["id"], expected=404)


class SharedWorkAssetsTests(unittest.TestCase):
    def test_packaged_assets_and_english_turkish_copy(self):
        view = (STATIC / "js/views/chat.js").read_text(encoding="utf-8")
        copy = (STATIC / "js/i18n.js").read_text(encoding="utf-8")
        self.assertEqual(load_asset("/app/js/views/chat.js")[0].decode(), view)
        self.assertEqual(load_asset("/app/js/i18n.js")[0].decode(), copy)
        self.assertNotRegex(view, r"\b(?:innerHTML|outerHTML|insertAdjacentHTML)\b|document\s*\.\s*write\s*\(")
        authored = dict(re.findall(r"^  (work\w+):\s*(\[\s*\"[^\"]*\"\s*,\s*\"[^\"]*\"\s*\]),", copy, re.M))
        names = set(re.findall(r'\bt\("(work\w+)"|\baction\("(work\w+)"', view))
        expected = {first or second for first, second in names} - {"workMode_", "workModeHint_", "workShare_"}
        expected |= {f"{prefix}_{mode}" for prefix in ("workMode", "workModeHint") for mode in MODES}
        expected |= {"workShare_sending", "workShare_sent", "workShare_unknown", "workQuotaBefore", "workQuotaAfter"}
        self.assertTrue(expected <= authored.keys(), expected - authored.keys())
        for key in expected:
            with self.subTest(key=key):
                en, tr = json.loads(authored[key])
                self.assertTrue(en.strip() and tr.strip())
                self.assertEqual(set(re.findall(r"\{\w+\}", en)), set(re.findall(r"\{\w+\}", tr)))

    @unittest.skipUnless(shutil.which("node"), "node is not installed")
    def test_composer_and_detail_actions_execute_as_es_modules(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            shutil.copytree(STATIC / "js", root / "js")
            (root / "package.json").write_text('{"type": "module"}', encoding="ascii")
            fixture = root / "shared-work.mjs"
            fixture.write_text(DOM_SCENARIO, encoding="utf-8")
            result = subprocess.run(
                [shutil.which("node"), str(fixture)], capture_output=True, text=True, shell=False,
                env={**os.environ, "TZ": "Europe/Istanbul"}, timeout=15,
            )
        self.assertEqual(result.returncode, 0, result.stderr)


DOM_SCENARIO = r"""
import assert from "node:assert/strict";
import {createHash, webcrypto} from "node:crypto";

class Element extends EventTarget {
  constructor(tag) {
    super();
    this.tag = tag;
    this.childNodes = [];
    this.attributes = {};
    this.classList = {toggle() {}};
    this.files = [];
    if (tag === "input" || tag === "textarea") this.value = "";
  }

  setAttribute(name, value) {
    this.attributes[name] = value;
    if (name === "hidden" || name === "required" || name === "disabled") this[name] = true;
  }
  append(...children) {
    for (const child of children) {
      const node = child instanceof Element ? child : Object.assign(new Element("#text"), {text: String(child)});
      node.parent = this;
      this.childNodes.push(node);
      if (this.tag === "select" && this.value == null) this.value = node.value;
    }
  }
  replaceChildren(...children) { this.text = ""; this.childNodes = []; this.append(...children); }
  set textContent(value) { this.text = value; this.childNodes = []; }
  get textContent() { return (this.text ?? "") + this.childNodes.map(child => child.textContent).join(""); }
  *findAll(tag) {
    if (this.tag === tag) yield this;
    for (const child of this.childNodes) yield* child.findAll(tag);
  }
  querySelector(tag) { return [...this.findAll(tag)][0]; }
  get lastElementChild() { return this.childNodes.at(-1); }
  getBoundingClientRect() { return {top: 500, bottom: 300}; }
  scrollIntoView() {}
  setCustomValidity(message) { this.validationMessage = message; }
  remove() { this.parent.childNodes = this.parent.childNodes.filter(child => child !== this); }
  showModal() { this.open = true; }
  close() { this.open = false; this.dispatchEvent(new Event("close")); }
  focus() {}
  click() { this.dispatchEvent(new Event("click")); }
  reportValidity() { return true; }
}

const dialogs = new Element("dialogs");
globalThis.Node = Element;
globalThis.location = {pathname: "/app", hash: "#/chat"};
globalThis.history = {replaceState: (_state, _title, hash) => { location.hash = hash; }};
globalThis.window = {innerHeight: 700};
Object.defineProperty(globalThis, "crypto", {value: webcrypto});
// Match the browser fixture's deterministic timing for the request fingerprint.
Object.defineProperty(crypto.subtle, "digest", {value: async (algorithm, bytes) => {
  assert.equal(algorithm, "SHA-256");
  return Uint8Array.from(createHash("sha256").update(bytes).digest()).buffer;
}});
globalThis.document = {
  documentElement: {lang: "en"}, getElementById: () => dialogs,
  createElement: tag => new Element(tag), createElementNS: (_, tag) => new Element(tag),
  createTextNode: () => new Element("#text"),
};
globalThis.FileReader = class {
  readAsDataURL() { this.result = "data:image/png;base64,dGVzdA=="; this.onload(); }
};

const {mountChat} = await import("./js/views/chat.js");
const {store} = await import("./js/store.js");
Date.now = () => Date.parse("2040-01-02T10:00:00Z");
const stage = new Element("main");
const requests = [];
let current = {id: "job", chat_id: "chat", title: "Fixture", mode: "analysis", status: "queued", cancelable: true, text: "Prompt"};
const quota = {profile: "fixture", observed_at: "2040-01-02T09:00:00Z",
  windows: [{name: "Weekly", remaining_pct: 42, stale: true}]};
let submitted;
globalThis.fetch = async (path, {method, body}) => {
  const data = body && JSON.parse(body);
  requests.push([method, path, data]);
  let response;
  if (path === "/api/projects") response = {projects: [{id: "workspace", name: "Fixture", path: "/fixture"}]};
  else if (path === "/api/work/folders?parent=") response = {parent: "", folders: [{name: "Fixture", path: "fixture"}]};
  else if (method === "POST" && path.endsWith("/work")) {
    submitted = data;
    response = {job: {...current, status: data.mode === "autopilot" ? "awaiting_approval" : "queued"}};
  } else if (path === "/api/chats" && method === "POST") {
    response = {chat: {id: "scoped", title: "New chat", workspace_id: data.workspace_id, messages: []}};
  } else if (path.startsWith("/api/chats/")) response = {chat: {id: store.chatId, messages: []}};
  else if (path.endsWith("?include=attribution")) {
    response = {attribution: [{subtask: 0, profile: "fixture", model: "fixture-model", tokens: 0,
      attempts: [{number: 2, status: "succeeded", profile: "fixture", retry: true, provider_switch: true}],
      account_quota: [quota]}]};
  } else if (method === "GET" && path === "/api/work/job") response = {job: current};
  else if (path.endsWith("/share")) response = {share: {destination: "Fixture owner", message: "<b>Literal result</b>", digest: "share"}};
  else if (method === "POST" && path.startsWith("/api/work/job/")) {
    if (path.endsWith("/approve")) current = {...current, status: "scheduled", approval: null};
    if (path.endsWith("/cancel")) current = {...current, status: "canceled", cancelable: false};
    if (path.endsWith("/resume")) current = {...current, status: "queued", cancelable: true};
    if (path.endsWith("/review")) current = {...current, review: {...current.review, passed: Number(data.passed)}};
    if (path.endsWith("/share/confirm")) current = {...current, share_state: "sent"};
    response = {job: current};
  } else throw new Error("Unexpected endpoint: " + path);
  return {ok: true, json: async () => response};
};

const signal = new AbortController().signal;
const tick = () => new Promise(resolve => setImmediate(resolve));
const view = mountChat({stage, signal, sessionSignal: signal, toast() {}, refresh: () => view.refresh({jobs: [current]})});
await tick();
const shown = node => node && !node.hidden && shownParent(node.parent);
const shownParent = node => !node || shown(node);
const named = (root, label) => [...root.findAll("button")].find(node => shown(node) && node.textContent === label);
const click = (root, label) => {
  const control = named(root, label);
  assert.ok(control, label);
  control.click();
};
const dialog = () => dialogs.childNodes.at(-1);
const post = () => requests.findLast(([method]) => method === "POST");
const change = (control, value) => {
  control.value = value;
  control.dispatchEvent(new Event("change"));
};
const openAssignment = () => {
  const method = [...stage.findAll("button")].find(button => button.attributes["data-work-mode"] === "work");
  assert.ok(method && !method.disabled, "Assign Work method");
  method.click();
  stage.querySelector("form").dispatchEvent(new Event("submit", {cancelable: true}));
  const panel = dialog();
  assert.ok(panel?.open);
  return panel;
};

for (const mode of ["analysis", "auto", "council", "court", "tournament", "shadow", "autopilot"]) {
  view.selectChat(null);
  await tick();
  const panel = openAssignment();
  const [modeSelect, candidates] = [...panel.findAll("select")];
  assert.deepEqual(modeSelect.childNodes.map(option => option.value),
    ["analysis", "auto", "council", "court", "tournament", "shadow", "autopilot"]);
  assert.deepEqual(candidates.childNodes.map(option => String(option.value)), ["2", "3", "4"]);
  change(modeSelect, mode);
  const [schedule, attachment] = [...panel.findAll("input")];
  assert.equal(candidates.parent.hidden, mode !== "tournament");
  assert.equal(schedule.parent.hidden, mode !== "autopilot");
  if (mode === "analysis") {
    click(panel, "Add folder");
    await tick();
    click(dialog(), "Choose folder");
    attachment.files = [{name: "notes.txt", size: 8, arrayBuffer: async () => new TextEncoder().encode("evidence")}];
  }
  if (mode === "shadow") attachment.files = [{name: "image.png", size: 4}];
  if (mode === "tournament") candidates.value = "4";
  if (mode === "autopilot") {
    assert.equal(schedule.attributes.type, "datetime-local");
    schedule.value = "2040-02-31T14:00";
    panel.querySelector("textarea").value = "Prompt";
    submitted = null;
    panel.querySelector("form").dispatchEvent(new Event("submit", {cancelable: true}));
    await tick();
    assert.equal(submitted, null);
    assert.match(panel.textContent, /valid date/);
    schedule.value = "2040-01-02T14:00";
  }
  panel.querySelector("textarea").value = "Prompt";
  panel.querySelector("form").dispatchEvent(new Event("submit", {cancelable: true}));
  await tick();
  assert.equal(submitted.mode, mode);
  assert.equal(post()[1], "/api/work");
  assert.match(submitted.request_id, /^[a-f0-9]{32}$/);
  assert.equal(submitted.candidate_count, mode === "tournament" ? 4 : undefined);
  assert.equal(submitted.run_at, mode === "autopilot" ? "2040-01-02T11:00:00.000Z" : undefined);
  if (mode === "analysis") {
    assert.equal(submitted.folder, "fixture");
    assert.deepEqual(submitted.attachment, {name: "notes.txt", text: "evidence"});
  }
  if (mode === "shadow") {
    assert.deepEqual(submitted.attachment, {name: "image.png", media_type: "image/png", data: "dGVzdA=="});
  }
}

const followUp = openAssignment();
change(followUp.querySelector("select"), "autopilot");
const [localTime, largeFile] = [...followUp.findAll("input")];
localTime.value = "2040-01-02T14:00";
largeFile.files = [{name: "large.png", size: 2_000_001}];
followUp.querySelector("textarea").value = "Follow up";
submitted = null;
followUp.querySelector("form").dispatchEvent(new Event("submit", {cancelable: true}));
await tick();
assert.equal(submitted, null);
assert.match(followUp.textContent, /size limit/);
largeFile.files = [];
followUp.querySelector("form").dispatchEvent(new Event("submit", {cancelable: true}));
await tick();
assert.equal(post()[1], "/api/chats/chat/work");
assert.equal(submitted.run_at, "2040-01-02T11:00:00.000Z");

const open = async job => {
  current = {...current, ...job};
  view.update({jobs: [current]});
  click(stage, "Workflow details");
  await tick();
  return dialog();
};
const expectPost = async (panel, button, path, data) => {
  click(panel, button);
  await tick();
  assert.deepEqual(post(), ["POST", "/api/work/job" + path, data]);
};
let panel = await open({mode: "autopilot", status: "awaiting_approval", run_at: "2040-01-02T11:00:00Z",
  approval: {digest: "schedule", runs: 1}});
assert.match(panel.textContent, /Scheduled runs: 1/);
assert.ok(panel.textContent.includes(new Date("2040-01-02T11:00:00Z").toLocaleString("en")));
assert.match(panel.textContent, /fixture-model.*0 tokens/);
assert.match(panel.textContent, /Attempt 2.*Retry.*Agent switched/);
assert.match(panel.textContent, /Cached account quota.*42% remaining.*Stale observation/);
await expectPost(panel, "Approve schedule", "/approve", {digest: "schedule"});
assert.equal(named(panel, "Approve schedule"), undefined);
await expectPost(panel, "Cancel", "/cancel", {});
assert.equal(named(panel, "Cancel"), undefined);
panel.close();

panel = await open({status: "paused_quota"});
await expectPost(panel, "Resume", "/resume", {});
assert.equal(named(panel, "Resume"), undefined);
current = {...current, status: "running"};
view.update({jobs: [current]});
await tick();
assert.match(panel.textContent, /Running/);
panel.close();

panel = await open({status: "succeeded", cancelable: false, result: "Fixture", review: {digest: "review", passed: null}});
assert.equal(named(panel, "Cancel"), undefined);
click(panel, "Record verdict");
await expectPost(panel, "Failed", "/review", {digest: "review", passed: false});
assert.equal(named(panel, "Record verdict"), undefined);
await expectPost(panel, "Share to Telegram", "/share", {});
assert.equal(panel.querySelector("pre").textContent, "<b>Literal result</b>");
assert.equal(panel.querySelector("b"), undefined);
click(panel, "Cancel");
assert.equal(named(panel, "Send to Telegram"), undefined);
await expectPost(panel, "Share to Telegram", "/share", {});
await expectPost(panel, "Send to Telegram", "/share/confirm", {digest: "share"});
assert.equal(named(panel, "Share to Telegram"), undefined);
assert.ok(requests.some(([method, path]) => method === "GET" && path === "/api/work/job?include=attribution"));
panel.close();

panel = await open({status: "succeeded", cancelable: true, private_copy: "/fixture/work-job"});
assert.match(panel.textContent, /\/fixture\/work-job/);
await expectPost(panel, "Remove", "/cancel", {delete_copy: true});
panel.close();
current = {...current, private_copy: null};

change(stage.querySelector("select"), "workspace");
const composer = stage.querySelector("form");
assert.ok(!composer.hidden);
const chatsBefore = requests.filter(([method, path]) => method === "POST" && path === "/api/chats").length;
await tick();
assert.equal(requests.filter(([method, path]) => method === "POST" && path === "/api/chats").length, chatsBefore);
composer.querySelector("textarea").value = "Project question";
composer.dispatchEvent(new Event("submit", {cancelable: true}));
await tick();
await tick();
const scopedPosts = requests.filter(([method]) => method === "POST").slice(-2);
assert.deepEqual([scopedPosts[0][1], scopedPosts[0][2].workspace_id], ["/api/chats", "workspace"]);
assert.equal(scopedPosts[1][1], "/api/chats/scoped/messages");
assert.equal(scopedPosts[1][2].text, "Project question");
assert.equal(scopedPosts[1][2].workspace_id, "workspace");
assert.equal(store.chatId, "scoped");
const scopedPanel = openAssignment();
scopedPanel.querySelector("textarea").value = "Project work";
scopedPanel.querySelector("form").dispatchEvent(new Event("submit", {cancelable: true}));
await tick();
assert.equal(post()[1], "/api/chats/scoped/work");
assert.equal(submitted.workspace_id, "workspace");
"""
