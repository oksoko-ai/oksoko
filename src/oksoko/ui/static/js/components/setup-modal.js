import {get, post, tryDemo} from "../api.js";
import {button, errorBox, field, h, pill, primary, run, showDialog} from "../dom.js";
import {t} from "../i18n.js";
import {agentLabel, agentReason, installAction, starterAgents} from "../views/agents.js";
import {agentLink, route} from "../router.js";
import {chooseFolder} from "../views/projects.js";

const steps = ["setupSystem", "setupProviders", "setupWorkspace", "setupOptionalProviders"];
const optionalStep = steps.length - 1;
const optionalSeenKey = "oksoko.setup.optionalProvidersSeen";
const dismissedKey = "oksoko.setup.dismissed";

export function setupStateKey(setup) {
  return JSON.stringify([setup.steps, setup.workspace_available, (setup.providers ?? []).map(item =>
    [item.id, item.state, item.detected, item.authenticated, item.ready])]);
}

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
      preview.replaceChildren(...[
        h("p", null, t("demoDigest"), " ", h("code", {class: "wrap"}, deliverable.manifest_sha256)),
        h("details", null, h("summary", null, t("demoPatch")), h("pre", null, deliverable.patch)),
        !apply && button(t("applyDemo"), () => {
          const confirm = primary(t("applyDemo"), () => {
            review.close();
            void run(start, error, () => simulate(true));
          });
          const review = showDialog(t("applyDemo"),
            h("div", {class: "stack"}, h("p", null, t("confirmDemoApply")), confirm));
        })].filter(Boolean));
    }
  }
  const start = primary(t("runDemo"), () => void run(start, error, () => simulate(false)));
  const preview = h("div", {class: "stack"});
  content.append(preview, h("div", {class: "row"}, start));
}

export function showSetup(ctx, initial, reopen = false) {
  if (!initial || route() === "agents") return;
  if (!reopen && initial.ready && (!initial.optional_providers?.length || optionalProvidersSeen())) return;
  try {
    const dismissed = localStorage.getItem(dismissedKey);
    if (!reopen && dismissed === setupStateKey(initial)) return;
    if (dismissed) localStorage.setItem(dismissedKey, "");
  } catch {
    // Storage may be unavailable.
  }
  let setup = initial;
  const nextStep = () => setup.ready ? optionalStep
    : Math.max(0, ["system", "providers", "workspace"].indexOf(setup.next_step));
  let step = nextStep();
  let providerId;
  let verification = "";
  let folder = "";
  const content = h("div", {class: "stack"});
  const dialog = showDialog(t("setup"), content);
  const dismiss = () => {
    try {
      localStorage.setItem(dismissedKey, setupStateKey(setup));
    } catch {
      // Storage may be unavailable.
    }
    dialog.close();
  };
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
        pill(t(setup.steps.system ? "ready" : "blocked"), setup.steps.system ? "ok" : "warn"),
        !setup.steps.system && h("p", {class: "muted"}, t("setupSystemBlocked")));
    } else if (step === 1) {
      const available = setup.providers.filter(item => item.checkable || starterAgents.includes(item.id));
      const agent = available.find(item => item.id === providerId) ?? available[0];
      const agentPage = h("a", {
        class: agent?.detected && agent.authenticated === false ? "button primary" : "button",
        href: agent ? agentLink(agent.id) : "#/agents", onclick: dismiss,
      }, t("openAgents"));
      const state = item => !item.detected ? "missing" : item.ready ? "ready"
        : item.authenticated === false ? "signInRequired" : "needsVerification";
      const agents = h("select", {value: agent?.id, onchange: () => {
        providerId = agents.value;
        verification = "";
        render();
        content.querySelector("select")?.focus();
      }}, available.map(item => h("option", {value: item.id},
        agentLabel(item), " · ", t(state(item)))));
      const verify = (agent?.authenticated === false ? button : primary)(t("verify"), () => void run(verify, error, async () => {
        setup = await post("/api/setup/providers", {providers: [agent.id]});
        const check = setup.verification?.find(item => item.name === agent.id);
        verification = check?.message || agentReason(check?.reason, t("setupVerifyHint"));
        if (typeof check?.routing_allowed === "boolean") {
          verification = [
            agentLabel(agent),
            t(check.authenticated === true ? "setupAccountVerified" : "setupAccountUnverified"),
            t(check.routing_allowed ? "setupRoutingAllowed" : "setupRoutingBlocked"),
            verification,
          ].join(" · ");
        }
        step = nextStep();
        void ctx.refresh();
        if (dialog.open) render();
      }));
      if (agent) {
        const name = agentLabel(agent);
        const refreshDetection = async () => {
          setup = await get("/api/setup/status");
          verification = "";
          if (dialog.open) render();
          await ctx.refresh();
        };
        const install = agent.install && installAction({refresh: refreshDetection}, agent);
        const recheck = button(t("recheckDetection"), () => void run(recheck, error, refreshDetection));
        panel.append(...[field(t("providers"), agents), h("p", {class: "muted"}, agent.detected
          ? t(agent.ready ? "agentDescReady" : agent.authenticated === false ? "setupSignInFirst" : "agentDescVerify")
          : t("setupAgentMissing", {name})),
        !agent.detected && h("div", {class: "row"}, install, recheck),
        agent.detected && agent.checkable && !agent.ready && verify].filter(Boolean));
      }
      panel.append(agentPage);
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
        step = nextStep();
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
          if (!provider.installed && plan) {
            action = installAction({refresh: async () => {
              setup = await get("/api/setup/status");
              if (dialog.open) render();
              await ctx.refresh();
            }}, {id: provider.id, kind: provider.id, install: plan});
          }
          if (!action) action = h("a", {class: "button", href: agentLink(provider.id), onclick: () => dialog.close()},
            t("openAgents"));
          return h("li", {class: "row between"}, h("span", null,
            h("strong", null, agentLabel(provider)), " · ", t(state),
            !provider.installed && plan && h("p", {class: "muted"}, t("installOnHost", {name: agentLabel(provider)})),
            provider.id === "openrouter" && !provider.installed && h("p", {class: "muted"}, t("agentDescNotConfigured"))),
          action);
        })));
    }
    content.replaceChildren(h("div", {class: "row", "aria-label": t("setup")}, steps.map((name, index) =>
      button(`${index + 1}. ${t(name)}`, () => { step = index; render(); }, {"aria-pressed": String(index === step)}))),
    panel, verification && h("p", {role: "status", class: "wrap"}, verification),
    error, h("div", {class: "row between"},
      h("div", {class: "row"},
        step !== optionalStep && button(t("setupLater"), dismiss), button(t("tryDemo"), showDemo)),
      h("div", {class: "row"},
        step < steps.length - 1 && button(t("continue"), () => { step++; render(); }),
        step === optionalStep && primary(t("setupOptionalSkip"), () => {
          if (setup.ready) finish();
          else dismiss();
        }))));
  }

  function finish() {
    dialog.close();
    ctx.toast(t("setupDone"));
    void ctx.refresh();
  }

  render();
  return dialog;
}
