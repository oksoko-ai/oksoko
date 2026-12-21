"""Offline profile and monitor presentation regressions."""

import shutil
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

from oksoko import telegram_miniapp as mini
from oksoko.models import Availability, QuotaSnapshot, QuotaWindow
from tests import test_v066_panel_ui as panel


class ProfilePresentationTests(unittest.TestCase):
    def test_shared_pool_and_limiting_window_use_same_reset(self):
        now = datetime(2026, 12, 1, tzinfo=timezone.utc)
        later = (now + timedelta(days=2)).isoformat()
        snap = QuotaSnapshot(
            "codex", Availability.EXHAUSTED, observed_at=now.isoformat(), quota_pool="team",
            windows=(QuotaWindow("5h", 40, reset_at=(now + timedelta(hours=1)).isoformat()),
                     QuotaWindow("weekly", 0, reset_at=later)),
        )
        rows, _ = mini.summarize_quota_snapshots({"a": snap, "b": snap}, now=now)
        self.assertTrue(all(row["shared_pool"] for row in rows))
        self.assertEqual((rows[0]["window"], rows[0]["remaining_pct"], rows[0]["reset_at"]),
                         ("weekly", 0, later))
        rows, _ = mini.summarize_quota_snapshots({"a": snap}, now=now + timedelta(hours=1))
        self.assertFalse(rows[0]["shared_pool"])
        self.assertEqual(rows[0]["availability"], "stale")


@unittest.skipUnless(shutil.which("node"), "Node.js required for panel fixture")
class ProfileBrowserTests(unittest.TestCase):
    browser = panel.PanelUiTests.browser

    @classmethod
    def setUpClass(cls):
        cls.module_dir = Path(cls.enterClassContext(tempfile.TemporaryDirectory()))
        shutil.copytree(panel.STATIC / "js", cls.module_dir / "js")
        (cls.module_dir / "package.json").write_text('{"type":"module"}', encoding="utf-8")

    def test_only_live_profile_assignments_and_stale_zero(self):
        self.browser(r"""
const {mountAgents} = await import("./js/views/agents.js");
const view = mountAgents(context);
const agents = ["codex", "codex-work"].map(id => ({id, kind: "codex", routable: true,
  quota: {status: "stale", remaining_pct: 0, window: "weekly", shared_pool: true, quota_pool: "team"}}));
const job = {status: "running", title: "Live job", steps: [
  {status: "running", phase: "plan", provider: "codex"},
  {status: "succeeded", provider: "codex"},
  {status: "running", provider: "codex-work"},
  {status: "running", provider: "codex-work"},
]};
view.update({agents, jobs: [job]});
const card = document.getElementById("agent-codex-work");
assert.equal(card.querySelector(".agent-active-jobs").textContent, t("activeJobs", {count: 1}) + job.title);
assert.ok(!document.getElementById("agent-codex").textContent.includes(job.title));
assert.ok(card.textContent.includes(t("quotaTelemetryStale")));
assert.ok(card.textContent.includes("weekly") && card.textContent.includes("team"));
assert.ok(card.querySelector(".quota-ring").getAttribute("aria-label").includes(t("quotaLastReading")));
view.update({agents, jobs: [{...job, status: "succeeded"}]});
assert.ok(!stage.textContent.includes(job.title));
""")

    def test_monitor_discards_data_on_denial(self):
        html = mini._render_html("fixture").decode()
        script = html.split('<script nonce="fixture">')[1].split("</script>")[0]
        self.browser(r"""
Element.prototype.appendChild = Element.prototype.append;
Element.prototype.removeChild = child => child.remove();
for (const id of ["subtitle", "banner", "activeList", "finishedList", "quotaList", "refreshBtn"]) {
  const node = new Element("div");
  node.setAttribute("id", id);
  node.classList.add = node.classList.remove = () => {};
  root.append(node);
}
window.Telegram = {WebApp: {initData: "fixture"}};
window.setInterval = () => {};
let status = 200;
globalThis.fetch = async (path, options) => {
  assert.equal(path, "/api/state");
  assert.equal(options.method, "GET");
  return json({jobs: [{id: 1, status: "running", agent: "codex", assigned: true},
    {id: 2, status: "running", agent: "codex", assigned: false}],
    quotas: [{name: "codex", availability: "stale", remaining_pct: 0, fresh: false}]}, status);
};
""" + script + r"""
await flush();
const refresh = document.getElementById("refreshBtn").listeners.get("click")[0];
for (const code of [401, 403, 0]) {
  const quota = document.getElementById("quotaList").textContent;
  assert.ok(quota.includes("Son okuma · %0") && !quota.includes("tükendi"));
  assert.ok(quota.includes("#1") && !quota.includes("#2"));
  status = code;
  if (!code) window.Telegram.WebApp.initData = "";
  await refresh();
  for (const id of ["activeList", "finishedList", "quotaList"]) {
    assert.equal(document.getElementById(id).textContent, "");
  }
  status = 200;
  await refresh();
}
""")
