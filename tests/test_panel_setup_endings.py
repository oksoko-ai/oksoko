"""Exercise setup with the string coercion used by native DOM mutation methods."""

import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

from tests.test_v066_panel_ui import BROWSER, STATIC


class FirstTaskDispatch(unittest.TestCase):
    def test_rechecks_policy_only_for_setup(self):
        from unittest.mock import Mock
        from oksoko.web import PanelJobs, Submission
        jobs = object.__new__(PanelJobs)
        jobs.engine = Mock()
        project = jobs.engine.store.get_project.return_value
        project.canonical_path = "/project"
        project.allowed_providers = ["one", "two"]
        project.auto_failover = True
        job = Submission("id", "project", "prompt", "one", first_task=True)
        self.assertEqual(jobs._dispatch(job), "error.project_policy")
        jobs.engine.run_managed_task.assert_not_called()
        self.assertIsNone(jobs._dispatch(Submission("normal", "project", "prompt", "one")))
        jobs.engine.run_managed_task.assert_called_once()


@unittest.skipUnless(shutil.which("node"), "Node.js is required for panel tests")
class SetupEndings(unittest.TestCase):
    def browser(self, scenario):
        with tempfile.TemporaryDirectory() as directory:
            shutil.copytree(STATIC / "js", Path(directory) / "js")
            (Path(directory) / "package.json").write_text('{"type":"module"}', encoding="utf-8")
            result = subprocess.run(["node", "--input-type=module"], cwd=directory, text=True,
                                    capture_output=True, input=BROWSER + r"""
const append = Element.prototype.append;
Element.prototype.append = function(...items) {
  append.call(this, ...items.map(item => item instanceof Element ? item : String(item)));
};
const {showSetup} = await import("./js/components/setup-modal.js");
const {applyPreferences} = await import("./js/i18n.js");
const clean = node => assert.doesNotMatch(node.textContent, /false|null|undefined/);
const change = (node, value) => { node.value = value; node.fire("change"); };
applyPreferences({lang: "en"});
""" + scenario)
            self.assertEqual(result.returncode, 0, result.stderr)

    def test_both_destinations_and_offline_resume(self):
        self.browser(r"""
const agent = {id: "codex", kind: "codex", detected: true, routable: true};
const calls = [];
globalThis.fetch = async (path, options) => {
  calls.push(options.method);
  if (path === "/api/projects") return json({projects: [{id:"p", name:"P", writable:true, providers:["codex"]}]});
  if (path === "/api/agents/status?project_id=p") return json({agents: [agent]});
  assert.fail(path);
};
for (const lang of ["en", "tr"]) for (const index of [0, 1]) {
  applyPreferences({lang});
  const endings = new Set();
  for (const state of [0, 1, 2, 3]) {
    local.clear();
    const setup = {steps:{system:true, workspace:state === 2}, providers:[{...agent, ready:state > 0}]};
    let dialog = showSetup(context, setup, true);
    clean(dialog);
    const choice = dialog.querySelectorAll("input")[index];
    choice.checked = true;
    choice.fire("change");
    click(dialog, t("continue"));
    clean(dialog);
    click(dialog, state === 3 ? (lang === "en" ? "Stay offline" : "Çevrimdışı kal") : t("continue"));
    await flush();
    clean(dialog);
    endings.add(dialog.querySelector("section").textContent);
    if (state === 3) {
      dialog.close();
      dialog = showSetup(context, setup, true);
      click(dialog, lang === "en" ? "Resume setup" : "Kuruluma devam et");
      assert.equal(dialog.querySelector("select").value, "codex");
    } else if (index === 0) {
      assert.ok(dialog.querySelectorAll("a").some(a => a.href === "#/settings?tab=integrations"));
      assert.equal(dialog.querySelectorAll("textarea").length, 0);
    }
    dialog.close();
  }
  assert.equal(endings.size, 4);
}
assert.deepEqual(calls, Array(8).fill("GET"));
""")

    def test_client_task_requires_selected_access_without_queue(self):
        self.browser(r"""
const account = {id:"codex", ready:true, routable:true};
const setup = {steps:{system:true, workspace:true}, providers:[account]};
local.set("oksoko.setup.choices", JSON.stringify({purposes:["client"], providerId:"codex", step:"summary"}));
for (const mode of ["skill_only","multi_project_readonly","multi_project_workflows"]) {
  for (const queue_running of [false, true]) {
    local.set("oksoko.connection", JSON.stringify({profile:"client", mode}));
    globalThis.fetch = async path => {
      if (path === "/api/projects") return json({projects:[{id:"p", name:"P", writable:true, providers:["codex"]}]});
      if (path === "/api/agents/status?project_id=p") return json({agents:[account]});
      assert.equal(path, "/api/integrations/clients");
      return json({queue_running, profiles:[{profile_id:"client", skills:[{status:"current"}],
        mcp:{status:"current",mode}}]});
    };
    const dialog = showSetup(context, setup, true);
    await flush();
    clean(dialog);
    assert.match(dialog.textContent, /Restart.*unverified/);
    assert.equal(!!dialog.querySelector("textarea"), mode === "skill_only" ||
      mode === "multi_project_workflows");
    const draft = dialog.querySelector("textarea");
    if (draft) {
      assert.match(draft.value, /run --mode solo --scope read_only --agent codex/);
      assert.doesNotMatch(draft.value, /work_submit|work submit|workspace_write/);
    }
    dialog.close();
  }
}
""")

    def test_client_task_pins_named_account_and_refuses_cross_account_failover(self):
        self.browser(r"""
const account = {id:"codex-work", ready:true, routable:true};
const setup = {steps:{system:true, workspace:true}, providers:[account]};
local.set("oksoko.setup.choices", JSON.stringify({purposes:["client","panel"], providerId:account.id, step:"summary"}));
const mode = "multi_project_workflows";
local.set("oksoko.connection", JSON.stringify({profile:"claude", mode}));
for (const auto_failover of [false, true]) {
  globalThis.fetch = async path => {
    if (path === "/api/projects") return json({projects:[{id:"p", name:"P", writable:true, auto_failover,
      providers:["codex",account.id]}]});
    if (path === "/api/agents/status?project_id=p") return json({agents:[account]});
    assert.equal(path, "/api/integrations/clients");
    return json({queue_running:true, profiles:[{profile_id:"claude", skills:[{status:"current"}],
      mcp:{status:"current",mode}}]});
  };
  const dialog = showSetup(context, setup, true);
  await flush();
  const draft = dialog.querySelector("textarea");
  if (auto_failover) {
    assert.equal(!!draft, false);
    assert.doesNotMatch(dialog.textContent, /Run first read-only task/);
    assert.match(dialog.textContent, /Automatic failover/);
  } else {
    assert.match(draft.value, /--project "\$PROJECT" --json run --mode solo --scope read_only --agent codex-work /);
    assert.match(draft.value, /local CLI only/);
    assert.doesNotMatch(draft.value, /work_submit|work submit|workspace_write/);
  }
  dialog.close();
}
""")

    def test_stale_project_and_client_are_not_substituted(self):
        self.browser(r"""
const account = {id:"one", ready:true, routable:true};
const setup = {steps:{system:true, workspace:true}, providers:[account]};
local.set("oksoko.setup.choices", JSON.stringify({purposes:["client","panel"], providerId:"one",
  projectId:"removed", step:"summary"}));
local.set("oksoko.connection", JSON.stringify({profile:"removed", mode:"skill_only"}));
globalThis.fetch = async path => {
  if (path === "/api/projects") return json({projects:[{id:"p", name:"P", writable:true, providers:["one"]}]});
  if (path === "/api/agents/status?project_id=p") return json({agents:[account]});
  assert.equal(path, "/api/integrations/clients");
  return json({profiles:[{profile_id:"new", skills:[{status:"current"}], mcp:{status:"missing"}}]});
};
const dialog = showSetup(context, setup, true);
await flush();
assert.doesNotMatch(dialog.textContent, /Run first read-only task/);
change(dialog.querySelector("select"), "p");
await flush();
assert.match(dialog.textContent, /Run first read-only task/);
assert.equal(!!dialog.querySelector("textarea"), false);
""")

    def test_explicit_profile_protection_preview_and_rollback(self):
        self.browser(r"""
const {mountSettings} = await import("./js/views/settings.js");
location.hash = "#/settings?tab=integrations";
const requests = [];
globalThis.fetch = async (path, options) => {
  if (path === "/api/projects") return json({projects:[]});
  if (path.endsWith("/status")) return json({clients:{}});
  if (path.endsWith("/clients")) return json({writable:true, profiles:["a","b","c"].map(profile_id => ({
    profile_id, skills:[{status:profile_id === "b" ? "blocked" : "missing"}],
    mcp:profile_id === "c" ? {status:"current",mode:"multi_project_workflows"} : {status:"missing"}
  }))});
  requests.push([path, JSON.parse(options.body)]);
  if (path.endsWith("preview")) return json({changes:[{action:"restore_entry", path:"fixture"}],revision:"review"});
  return json({backup_id:"backup",rolled_back:true});
};
mountSettings(context);
await flush();
const card = stage.querySelector(".client-connections");
const [profile, mode] = card.querySelectorAll("select");
const preview = card.querySelectorAll("button").find(b => b.textContent === t("preview"));
assert.equal(profile.value, "");
assert.equal(local.has("oksoko.connection"), false);
assert.ok(preview.disabled);
change(profile,"b");
assert.ok(preview.disabled);
change(profile,"c");
assert.equal(mode.value, "skill_only");
change(mode,"multi_project_readonly");
assert.ok(preview.disabled);
change(profile,"a");
assert.deepEqual(requests, []);
for (const item of mode.options) {
  change(mode,item.value);
  clean(card);
  click(card,t("preview"));
  await flush();
  assert.deepEqual(requests.at(-1), ["/api/integrations/client-preview",{profile:"a", mode:item.value}]);
  clean(dialogs);
  click(dialogs,t("close"));
}
card.querySelector("input").value = "backup";
click(card,"Preview rollback");
await flush();
assert.deepEqual(requests.at(-1), ["/api/integrations/rollback-preview",{backup_id:"backup"}]);
click(dialogs,"Restore backup");
await flush();
assert.deepEqual(requests.at(-1), ["/api/integrations/rollback",{backup_id:"backup",confirmed:true,revision:"review"}]);
assert.equal(requests.length,5);
""")
