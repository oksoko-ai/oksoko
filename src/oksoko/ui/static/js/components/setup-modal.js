import {get, post, tryDemo} from "../api.js";
import {button, errorBox, field, h, pill, primary, run, showDialog} from "../dom.js";
import {t} from "../i18n.js";
import {chooseFolder} from "../views/projects.js";

const steps = ["setupSystem", "setupProviders", "setupWorkspace"];

export function showDemo() {
  const progress = h("ol", {"aria-live": "polite"});
  const error = errorBox();
  const content = h("div", {class: "stack"}, h("p", null, t("demoNotice")), progress, error);
  const dialog = showDialog(t("tryDemo"), content);
  const start = primary(t("runDemo"), () => void run(start, error, async () => {
    progress.replaceChildren();
    preview.replaceChildren();
    const {deliverable} = await tryDemo(event => {
      if (dialog.open) progress.append(h("li", null, t("demo_" + event.stage)));
    });
    if (dialog.open) {
      preview.replaceChildren(
        h("p", null, t("demoDigest"), " ", h("code", {class: "wrap"}, deliverable.manifest_sha256)),
        h("details", null, h("summary", null, t("demoPatch")), h("pre", null, deliverable.patch)));
    }
  }));
  const preview = h("div", {class: "stack"});
  content.append(preview, h("div", {class: "row"}, start));
}

export function showSetup(ctx, initial) {
  if (initial?.ready !== false) return;
  let setup = initial;
  let step = Math.max(0, ["system", "providers", "workspace"].indexOf(setup.next_step));
  let folder = "";
  const content = h("div", {class: "stack"});
  const dialog = showDialog(t("setup"), content);

  function render() {
    const error = errorBox();
    const panel = h("section", {class: "card"}, h("h3", null, t(steps[step])));
    if (step === 0) {
      panel.append(h("p", null, setup.system.platform, " · Python ", setup.system.python_version),
        pill(t(setup.steps.system ? "ready" : "blocked"), setup.steps.system ? "ok" : "warn"));
    } else if (step === 1) {
      const available = setup.providers.filter(item => item.checkable);
      const agents = h("select", null, available.map(item => h("option", {value: item.id}, item.id)));
      const verify = primary(t("verify"), () => void run(verify, error, async () => {
        setup = await post("/api/setup/providers", {providers: [agents.value]});
        void ctx.refresh();
        if (dialog.open) render();
      }));
      if (available.length) panel.append(field(t("providers"), agents), verify);
      panel.append(pill(t(setup.steps.providers ? "ready" : "needsVerification"), setup.steps.providers ? "ok" : "warn"),
        h("a", {class: "button", href: "#/agents", onclick: () => dialog.close()}, t("openAgents")));
    } else {
      const kind = h("select", null, setup.workspace_types.map(value => h("option", {value}, t(value))));
      const choose = button(folder || t("chooseFolder"), () => chooseFolder(value => {
        folder = value;
        if (dialog.open) {
          choose.textContent = folder;
          save.disabled = false;
        }
      }, folder), {disabled: !setup.workspace_available});
      const save = primary(t("save"), () => void run(save, error, async () => {
        await post("/api/setup/workspace", {folder, workspace_type: kind.value});
        setup = await get("/api/setup/status");
        if (setup.ready) finish();
        else if (dialog.open) render();
      }), {disabled: !folder || setup.steps.workspace});
      panel.append(choose, field(t("workspaceType"), kind), save,
        pill(t(setup.steps.workspace ? "ready" : "pending"), setup.steps.workspace ? "ok" : "neutral"));
    }
    content.replaceChildren(h("div", {class: "row", "aria-label": t("setup")}, steps.map((name, index) =>
      button(`${index + 1}. ${t(name)}`, () => { step = index; render(); }, {"aria-pressed": String(index === step)}))),
    panel, error, h("div", {class: "row between"},
      h("div", {class: "row"}, button(t("setupLater"), () => dialog.close()), button(t("tryDemo"), showDemo)),
      h("div", {class: "row"},
        step < steps.length - 1 && button(t("continue"), () => { step++; render(); }),
        setup.ready && primary(t("setupDone"), finish))));
  }

  function finish() {
    dialog.close();
    ctx.toast(t("setupDone"));
    void ctx.refresh();
  }

  render();
}
