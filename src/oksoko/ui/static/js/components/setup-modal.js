import {get, post, tryDemo} from "../api.js";
import {button, errorBox, field, h, pill, primary, run, showDialog} from "../dom.js";
import {t} from "../i18n.js";
import {agentLabel, installCli} from "../views/agents.js";
import {chooseFolder} from "../views/projects.js";

const steps = ["setupSystem", "setupProviders", "setupWorkspace", "setupOptionalProviders"];
const optionalStep = steps.length - 1;
const optionalSeenKey = "oksoko.setup.optionalProvidersSeen";

function optionalProvidersSeen() {
  try {
    return localStorage.getItem(optionalSeenKey) === "true";
  } catch {
    return false;
  }
}

export function showDemo() {
  const progress = h("ol", {"aria-live": "polite"});
  const error = errorBox();
  const content = h("div", {class: "stack"}, h("p", null, t("demoNotice")), progress, error);
  const dialog = showDialog(t("tryDemo"), content);
  async function simulate(apply) {
    progress.replaceChildren();
    preview.replaceChildren();
    const {deliverable} = await tryDemo(event => {
      if (dialog.open) progress.append(h("li", null, t("demo_" + event.stage)));
    }, apply);
    if (dialog.open) {
      preview.replaceChildren(
        h("p", null, t("demoDigest"), " ", h("code", {class: "wrap"}, deliverable.manifest_sha256)),
        h("details", null, h("summary", null, t("demoPatch")), h("pre", null, deliverable.patch)),
        !apply && button(t("applyDemo"), () => {
          const confirm = primary(t("applyDemo"), () => {
            review.close();
            void run(start, error, () => simulate(true));
          });
          const review = showDialog(t("applyDemo"),
            h("div", {class: "stack"}, h("p", null, t("confirmDemoApply")), confirm));
        }));
    }
  }
  const start = primary(t("runDemo"), () => void run(start, error, () => simulate(false)));
  const preview = h("div", {class: "stack"});
  content.append(preview, h("div", {class: "row"}, start));
}

export function showSetup(ctx, initial) {
  if (!initial || (initial.ready && (!initial.optional_providers?.length || optionalProvidersSeen()))) return;
  let setup = initial;
  let step = setup.ready ? optionalStep : Math.max(0, ["system", "providers", "workspace"].indexOf(setup.next_step));
  let folder = "";
  const content = h("div", {class: "stack"});
  const dialog = showDialog(t("setup"), content);
  dialog.addEventListener("close", () => {
    if (step === optionalStep) {
      try {
        localStorage.setItem(optionalSeenKey, "true");
      } catch {
        // The panel can still be used with browser storage disabled.
      }
    }
  });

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
        if (setup.ready) step = optionalStep;
        void ctx.refresh();
        if (dialog.open) render();
      }));
      if (available.length) panel.append(field(t("providers"), agents), verify);
      panel.append(pill(t(setup.steps.providers ? "ready" : "needsVerification"), setup.steps.providers ? "ok" : "warn"),
        h("a", {class: "button", href: "#/agents", onclick: () => dialog.close()}, t("openAgents")));
    } else if (step === 2) {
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
        if (setup.ready) step = optionalStep;
        if (dialog.open) render();
      }), {disabled: !folder || setup.steps.workspace});
      panel.append(choose, field(t("workspaceType"), kind), save,
        pill(t(setup.steps.workspace ? "ready" : "pending"), setup.steps.workspace ? "ok" : "neutral"));
    } else {
      panel.append(h("p", null, t("setupOptionalNotice")),
        h("ul", {class: "stack"}, (setup.optional_providers ?? []).map(provider => {
          const plan = provider.install_plan;
          const state = provider.ide_only ? "setupOptionalIdeOnly"
            : !provider.installed ? "setupOptionalMissing"
            : provider.authenticated === true ? "setupOptionalSignedIn"
            : provider.authenticated === false ? "setupOptionalSignIn" : "setupOptionalUnchecked";
          let action;
          if (!provider.installed && ["winget", "homebrew"].includes(plan?.method)) {
            action = button(t("installCli"), () => installCli({refresh: async () => {
              setup = await get("/api/setup/status");
              if (dialog.open) render();
              await ctx.refresh();
            }}, {id: provider.id, kind: provider.id, install: plan}));
          } else if (!provider.installed && plan?.url) {
            action = h("a", {class: "button", href: plan.url, target: "_blank", rel: "noopener noreferrer"},
              t("installPage"));
          }
          return h("li", {class: "row between"}, h("span", null,
            h("strong", null, agentLabel(provider)), " · ", t(state)), action);
        })));
    }
    content.replaceChildren(h("div", {class: "row", "aria-label": t("setup")}, steps.map((name, index) =>
      button(`${index + 1}. ${t(name)}`, () => { step = index; render(); }, {"aria-pressed": String(index === step)}))),
    panel, error, h("div", {class: "row between"},
      h("div", {class: "row"},
        step !== optionalStep && button(t("setupLater"), () => dialog.close()), button(t("tryDemo"), showDemo)),
      h("div", {class: "row"},
        step < steps.length - 1 && button(t("continue"), () => { step++; render(); }),
        step === optionalStep && primary(t("setupOptionalSkip"), () => {
          if (setup.ready) finish();
          else dialog.close();
        }))));
  }

  function finish() {
    dialog.close();
    ctx.toast(t("setupDone"));
    void ctx.refresh();
  }

  render();
}
