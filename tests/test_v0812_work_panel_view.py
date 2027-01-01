"""The panel shows why a job waits, a missing review, and the confirmed restart of an interrupted step."""

import shutil
import tempfile
import unittest
from pathlib import Path

import test_v066_panel_ui as panel_ui


@unittest.skipUnless(shutil.which("node"), "Node.js is required to execute the panel modules")
class WorkTrackingViewTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.module_dir = Path(cls.enterClassContext(tempfile.TemporaryDirectory()))
        shutil.copytree(panel_ui.STATIC / "js", cls.module_dir / "js")
        (cls.module_dir / "package.json").write_text('{"type":"module"}', encoding="utf-8")

    def browser(self, scenario):
        panel_ui.PanelUiTests.browser(self, scenario)

    def test_interrupted_step_restarts_only_after_the_preview_is_confirmed(self):
        self.browser(r"""
const {openWorkDetails} = await import("./js/views/chat.js");
const recovery = {can_resume: true, message: "TR yarıda kaldı", message_en: "EN interrupted step", digest: "listed"};
const job = {id: "a".repeat(32), title: "Report", text: "Report", mode: "analysis", status: "needs_review",
  error: "İnceleme gerekiyor", recovery, updated_at: "2027-01-01T00:00:00Z"};
const bodies = [];
globalThis.fetch = async (path, options) => {
  if (path.endsWith("/resume")) {
    const body = JSON.parse(options.body);
    bodies.push(body);
    return json(body.confirm ? {job: {...job, status: "queued"}}
      : {preview: {...recovery, preview: true, digest: "previewed"}});
  }
  return json({job});
};
openWorkDetails(context, job);
await flush();
assert.ok(dialogs.textContent.includes("yarıda kaldı") || dialogs.textContent.includes("interrupted step"));
click(dialogs, t("resume"));
await flush();
assert.deepEqual(bodies, [{}]);
click(dialogs.querySelector("section"), t("resume"));
await flush();
assert.deepEqual(bodies, [{}, {confirm: true, digest: "previewed"}]);
""")

    def test_waiting_reason_and_missing_review_are_visible(self):
        self.browser(r"""
const {openWorkDetails} = await import("./js/views/chat.js");
const job = {id: "b".repeat(32), title: "Report", text: "Report", mode: "council", status: "queued",
  wait_reason: {code: "another_job_running", message: "WAITING", message_en: "WAITING"},
  review_summary: {notice: "REVIEW-MISSING", notice_en: "REVIEW-MISSING"}};
globalThis.fetch = async () => json({job});
openWorkDetails(context, job);
await flush();
assert.ok(dialogs.textContent.includes("WAITING"));
assert.ok(dialogs.textContent.includes("REVIEW-MISSING"));
assert.ok(!dialogs.querySelectorAll("button").some(node => node.textContent.trim() === t("resume")));
""")
