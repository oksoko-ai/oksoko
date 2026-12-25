"""Exercise Work composer routing and scope isolation with mocked fetch."""

import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

from test_v066_panel_ui import BROWSER, STATIC


@unittest.skipUnless(shutil.which("node"), "Node.js is required to execute the panel modules")
class WorkComposerTests(unittest.TestCase):
    def browser(self, scenario):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            shutil.copytree(STATIC / "js", root / "js")
            (root / "package.json").write_text('{"type":"module"}', encoding="ascii")
            result = subprocess.run(
                ["node", "--input-type=module"], cwd=root, input=BROWSER + SETUP + scenario,
                capture_output=True, text=True, timeout=20, check=False,
            )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_project_scope_late_response_and_uncertain_write(self):
        self.browser(r"""
location.hash = "#/chat?project=alpha";
const view = mountChat(context);
await view.refresh({});
assert.equal(target().value, "alpha");
assert.equal(location.hash, "#/chat?workspace=alpha");
assert.equal(posts.length, 0);

mode("inspect");
edit("a".repeat(2001));
submit();
assert.equal(posts.length, 0);
edit("Inspect Alpha");
submit();
submit();
assert.deepEqual(posts, [["/api/jobs", {project_id: "alpha", scope: "read_only", prompt: "Inspect Alpha"}]]);
respond(json({id: "read", status: "queued"}, 202));
await flush();
assert.equal(editor().value, "");
assert.equal(stage.querySelector(".work-feedback").hidden, false);
assert.equal(stage.querySelector(".work-feedback").querySelector("a").href, "#/jobs?project=alpha&type=task&id=read");

edit("Edit Alpha");
mode("write");
submit();
assert.equal(posts.length, 1);
approve();
submit();
submit();
assert.deepEqual(posts.at(-1), ["/api/jobs", {project_id: "alpha", scope: "workspace_write", prompt: "Edit Alpha"}]);
assert.equal(posts.length, 2);

choose("beta");
assert.equal(editor().value, "");
assert.equal(approval().checked, false);
edit("Beta draft");
respond(json({id: "write", status: "queued"}, 202));
await flush();
assert.equal(editor().value, "Beta draft");
assert.equal(stage.querySelector(".work-feedback").hidden, true);

choose("alpha");
assert.equal(editor().value, "");
edit("An uncertain write");
mode("write");
approve();
submit();
respond(json({error: "Gateway disconnected"}, 502));
await flush();
assert.equal(editor().value, "An uncertain write");
assert.equal(stage.querySelector(".work-project-notice").hidden, false);
assert.equal(approval().checked, false);
choose("beta");
assert.equal(editor().value, "Beta draft");
choose("alpha");
assert.equal(editor().value, "An uncertain write");
mode("write");
approve();
submit();
assert.equal(posts.length, 3);
assert.equal(storage.get("oksoko.writeUnconfirmed.alpha"), "1");

stage.replaceChildren();
const reloaded = await import("./js/views/chat.js?reload");
await reloaded.mountChat(context).refresh({});
mode("write");
approve();
submit();
assert.equal(posts.length, 3);
""")

    def test_question_and_joint_reply_use_conversation_routes(self):
        self.browser(r"""
const view = mountChat(context);
await view.refresh({});
edit("Unscoped question");
submit();
await flush();
const [[created, {chat_id: chatId, ...scope}]] = posts;
assert.deepEqual([posts.length, created, scope], [1, "/api/chats", {}]);
assert.match(chatId, /^[0-9a-f]{32}$/);
respond(json({chat: {id: "general", title: "Question", messages: []}}, 201));
await flush();
assert.equal(posts.at(-1)[0], "/api/chats/general/messages");
assert.deepEqual(Object.keys(posts.at(-1)[1]).sort(), ["request_id", "text"]);
respond(json({chat: {id: "general", title: "Question", messages: []}}));
await flush();

choose("beta");
edit("Scoped question");
assert.match(stage.querySelector(".work-authority").textContent, /Proje dosyaları okunmaz/);
submit();
await flush();
assert.deepEqual([posts.at(-1)[0], posts.at(-1)[1].workspace_id], ["/api/chats", "beta"]);
respond(json({chat: {id: "beta-chat", workspace_id: "beta", title: "Question", messages: []}}, 201));
await flush();
const [path, {request_id, ...message}] = posts.at(-1);
assert.equal(path, "/api/chats/beta-chat/messages");
assert.match(request_id, /^[0-9a-f]{32}$/);
assert.deepEqual(message, {workspace_id: "beta", text: "Scoped question"});
respond(json({chat: {id: "beta-chat", workspace_id: "beta", title: "Question", messages: []}}));
await flush();

edit("Joint response");
mode("joint");
submit();
await flush();
const [workPath, {request_id: workId, ...work}] = posts.at(-1);
assert.equal(workPath, "/api/chats/beta-chat/work");
assert.match(workId, /^[0-9a-f]{32}$/);
assert.deepEqual(work, {workspace_id: "beta", mode: "council", text: "Joint response"});
respond(json({job: {id: "joint", chat_id: "beta-chat", mode: "council", status: "queued"}}, 202));
await flush();
assert.equal(editor().value, "");
""")

    def test_project_queue_full_allows_reviewed_retry_but_gateway_response_stays_held(self):
        self.browser(r"""
const view = mountChat(context);
await view.refresh({});
choose("alpha");
mode("inspect");
edit("Inspect fixture");
submit();
assert.equal(posts.length, 1);
respond(json({error: "Queue full", code: "error.queue_full"}, 503));
await flush();
assert.equal(editor().value, "Inspect fixture");
assert.equal(stage.querySelector(".work-project-notice").hidden, true);
submit();
assert.equal(posts.length, 2);
respond(json({error: "Gateway unavailable"}, 503));
await flush();
assert.equal(editor().value, "Inspect fixture");
assert.equal(stage.querySelector(".work-project-notice").hidden, false);
submit();
assert.equal(posts.length, 2);
click(stage.querySelector(".work-project-notice"), t("projectSubmissionRecover"));
submit();
assert.equal(posts.length, 3);
respond(json({id: "read", status: "queued"}, 202));
await flush();
""")

    def test_target_change_invalidates_pending_attachment_read(self):
        self.browser(r"""
const view = mountChat(context);
await view.refresh({});
choose("alpha");
edit("Summarize this attachment");
mode("work");
submit();
const assignment = dialogs.lastElementChild;
let finishRead;
assignment.querySelectorAll("input").find(control => control.getAttribute("type") === "file").files = [
  {name: "notes.txt", size: 4, arrayBuffer: () => new Promise(resolve => { finishRead = resolve; })},
];
assignment.querySelector("form").fire("submit");
await flush();
assert.equal(typeof finishRead, "function");
choose("beta");
assert.equal(assignment.open, false);
edit("Beta text");
finishRead(new TextEncoder().encode("Note"));
await flush();
assert.equal(posts.length, 0);
assert.equal(editor().value, "Beta text");
mode("work");
submit();
assert.equal(dialogs.lastElementChild.querySelectorAll("input")
  .find(control => control.getAttribute("type") === "file").files.length, 0);
""")


SETUP = r"""
const {mountChat} = await import("./js/views/chat.js");
const projects = [
  {id: "alpha", name: "Alpha", writable: true},
  {id: "beta", name: "Beta", writable: true},
];
const posts = [];
let respond;
sessionStorage.removeItem = key => storage.delete(key);
globalThis.fetch = async (path, {method, body}) => {
  if (method === "GET") {
    assert.equal(path, "/api/projects");
    return json({projects});
  }
  posts.push([path, JSON.parse(body)]);
  return new Promise(resolve => { respond = resolve; });
};
const target = () => stage.querySelector("select");
const editor = () => stage.querySelector("textarea");
const approval = () => stage.querySelector(".work-write-approval").querySelector("input");
const edit = text => { editor().value = text; editor().fire("input"); };
const choose = id => { target().value = id; target().fire("change"); };
const mode = name => stage.querySelectorAll("[data-work-mode]")
  .find(button => button.getAttribute("data-work-mode") === name).fire("click");
const approve = () => { approval().checked = true; approval().fire("change"); };
const submit = () => stage.querySelector("form").fire("submit");
"""
