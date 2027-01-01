"""Panel regressions for previewing unfinished deliveries from the jobs card."""

import shutil
import tempfile
import unittest
from pathlib import Path

import test_v066_panel_ui as panel_ui


@unittest.skipUnless(shutil.which("node"), "Node.js is required to execute the panel modules")
class UnfinishedPreviewTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.module_dir = Path(cls.enterClassContext(tempfile.TemporaryDirectory()))
        shutil.copytree(panel_ui.STATIC / "js", cls.module_dir / "js")
        (cls.module_dir / "package.json").write_text('{"type":"module"}', encoding="utf-8")

    def browser(self, scenario):
        panel_ui.PanelUiTests.browser(self, scenario)

    def test_needs_review_write_task_card_previews_unfinished_delivery(self):
        self.browser(r"""
const {mountProjects} = await import("./js/views/projects.js");
const project = {id: "p", name: "Example", providers: ["codex"], writable: true};
const delivery = {task_id: "writer", title: "Timed out write", verified: true, unfinished: true,
  applied: false, file_count: 1, files: [{path: "app.txt", status: "M"}],
  manifest_sha256: "digest", diff_summary: {added: 0, modified: 1, deleted: 0}};
let applied = false;
globalThis.fetch = async (path, options) => {
  if (path === "/api/projects") return json({projects: [project]});
  if (path === "/api/projects/p") return json({writable: true, settings: {quota_reserves: {}}, jobs: [
    {id: "writer", title: "Timed out write", status: "needs_review", scope: "workspace_write",
      error: "The agent ran out of time. Its unfinished changes were captured for review."},
  ]});
  if (path === "/api/projects/p/deliverables") return json({deliverables: [delivery]});
  if (path.endsWith("/preview")) return json({manifest_sha256: "digest", unrelated_changed_files: [],
    lines: [{kind: "add", text: "+partial"}], proof: {claims: []}});
  if (path.endsWith("/apply")) {
    applied = true;
    return json({});
  }
  assert.fail(path);
};
const view = mountProjects(context);
await view.refresh();
const card = stage.querySelector("article");
assert.ok(card);
assert.ok(card.textContent.includes("Timed out write"));
assert.ok(card.textContent.includes(t("deliveryUnfinished")));
assert.ok(card.textContent.includes(t("deliveryUnfinishedHint")));
assert.ok(!card.querySelectorAll("button").some(node => node.textContent.trim() === t("apply")));
click(card, t("preview"));
await flush();
assert.ok(dialogs.textContent.includes(t("deliveryUnfinishedHint")));
assert.ok(dialogs.textContent.includes("+partial"));
assert.equal(applied, false);
""")

    def test_other_states_do_not_gain_the_preview_button(self):
        self.browser(r"""
const {mountProjects} = await import("./js/views/projects.js");
const project = {id: "p", name: "Example", providers: ["codex"], writable: true};
const delivery = {task_id: "writer", title: "Failed write", verified: true, unfinished: true,
  applied: false, file_count: 1, files: [{path: "app.txt", status: "M"}],
  manifest_sha256: "digest", diff_summary: {added: 0, modified: 1, deleted: 0}};
globalThis.fetch = async path => {
  if (path === "/api/projects") return json({projects: [project]});
  if (path === "/api/projects/p") return json({writable: true, settings: {quota_reserves: {}}, jobs: [
    {id: "writer", title: "Failed write", status: "failed", scope: "workspace_write", error: "process_error"},
  ]});
  if (path === "/api/projects/p/deliverables") return json({deliverables: [delivery]});
  assert.fail(path);
};
const view = mountProjects(context);
await view.refresh();
const card = stage.querySelector("article");
assert.ok(card);
assert.ok(card.textContent.includes("Failed write"));
assert.ok(!card.querySelectorAll("button").some(node => node.textContent.trim() === t("preview")));
""")
