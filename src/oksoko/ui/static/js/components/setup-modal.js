import {get, post, tryDemo} from "../api.js";
import {button, errorBox, field, h, pill, primary, run, showDialog} from "../dom.js";
import {locale, t} from "../i18n.js";
import {agentLabel, agentReason, installAction} from "../views/agents.js";
import {agentLink, route} from "../router.js";
import {chooseFolder} from "../views/projects.js";

const steps = {system: "setupSystem", providers: "setupProviders", workspace: "setupWorkspace"};
const dismissedKey = "oksoko.setup.dismissed";
const purposes = ["client", "panel", "telegram"];
const copy = {
  purpose: ["Where do you want to use Oksoko?", "Oksoko’yu nerede kullanmak istiyorsunuz?"],
  client: ["In my AI client", "Yapay zekâ istemcimde"],
  panel: ["In the web panel", "Web panelinde"],
  telegram: ["In Telegram (optional)", "Telegram’da (isteğe bağlı)"],
  discovery: ["Local agent discovery", "Yerel ajan keşfi"],
  cached: ["Results use local discovery and saved checks. Verifying the selected agent can contact its provider.",
    "Sonuçlar yerel keşfe ve kayıtlı kontrollere dayanır. Seçili ajanı doğrulamak sağlayıcıya bağlanabilir."],
  installedSignIn: ["Installed · sign-in required", "Kurulu · oturum açılmalı"],
  installedUnchecked: ["Installed · readiness unchecked", "Kurulu · hazır olma durumu kontrol edilmedi"],
  signedInPending: ["Signed in · readiness pending", "Oturum açık · hazır olma durumu bekliyor"],
  installedBlocked: ["Installed · routing blocked", "Kurulu · yönlendirme engellendi"],
  oneAgent: ["One ready agent is enough. You can use the offline demo without connecting any accounts.",
    "Hazır bir ajan yeterli. Hesap bağlamadan çevrimdışı demoyu kullanabilirsiniz."],
  workspaceHint: ["Save registers the selected folder as an Oksoko workspace. You can skip this and register one later.",
    "Kaydet, seçili klasörü Oksoko çalışma alanı olarak kaydeder. Bu adımı atlayıp daha sonra kayıt yapabilirsiniz."],
  nextActions: ["Your next steps", "Sonraki adımlarınız"],
  panelReady: ["The panel has a workspace and at least one ready agent.",
    "Panelde bir çalışma alanı ve en az bir hazır ajan var."],
  panelPending: ["The panel is open. To run real work, set up a ready agent and a workspace.",
    "Panel açık. Gerçek görevler için hazır bir ajan ve çalışma alanı ayarlayın."],
  skillHint: ["Review or verify the Oksoko Skill for your chosen client in Settings → Integrations.",
    "Ayarlar → Entegrasyonlar altında seçtiğiniz istemcinin Oksoko becerisini inceleyin veya doğrulayın."],
  telegramHint: ["Set up or verify Telegram privately in Settings → Telegram.",
    "Ayarlar → Telegram altında Telegram’ı gizli olarak kurun veya doğrulayın."],
  demoComplete: ["Offline demo completed.", "Çevrimdışı demo tamamlandı."],
  skipWorkspace: ["Skip workspace", "Çalışma alanını atla"],
  finish: ["Close setup", "Kurulumu kapat"],
};
const message = key => copy[key][locale.lang === "tr" ? 1 : 0];

export function setupStateKey(setup) {
  return JSON.stringify([setup.steps, setup.workspace_available, (setup.providers ?? []).map(item =>
    [item.id, item.state, item.detected, item.authenticated, item.ready]),
  (setup.optional_providers ?? []).map(item => [item.id, item.installed, item.ide_only, item.authenticated])]);
}

export function showDemo(onComplete) {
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
      onComplete?.();
    }
  }
  const start = primary(t("runDemo"), () => void run(start, error, () => simulate(false)));
  const preview = h("div", {class: "stack"});
  content.append(preview, h("div", {class: "row"}, start));
}

export function showSetup(ctx, initial, reopen = false) {
  if (!initial || route() === "agents") return;
  if (!reopen && initial.ready) return;
  try {
    if (!reopen && localStorage.getItem(dismissedKey) === setupStateKey(initial)) return;
  } catch {
    // Storage may be unavailable.
  }

  let setup = initial;
  let step = "purpose";
  const selected = new Set();
  let providerId;
  let verification = "";
  let folder = "";
  let workspaceType;
  let demoComplete = false;
  const content = h("div", {class: "stack"});
  const dialog = showDialog(t("setup"), content);
  const demoStatus = h("p", {role: "status", hidden: true});

  function dismiss() {
    try {
      localStorage.setItem(dismissedKey, setupStateKey(setup));
    } catch {
      // Storage may be unavailable.
    }
    dialog.close();
  }

  function go(next) {
    step = next;
    render();
    content.querySelector("h3")?.focus();
  }

  function demo() {
    showDemo(() => {
      demoComplete = true;
      demoStatus.hidden = false;
      demoStatus.textContent = message("demoComplete");
    });
  }

  function choosePurposes(panel) {
    const next = primary(t("continue"), () => go(hasDiscovery() ? "providers" : "summary"),
      {disabled: selected.size === 0});
    panel.append(h("div", {class: "stack"}, purposes.map(purpose =>
      h("label", {class: "row"}, h("input", {type: "checkbox", checked: selected.has(purpose),
        onchange: event => {
          if (event.currentTarget.checked) selected.add(purpose);
          else selected.delete(purpose);
          next.disabled = selected.size === 0;
        }}), message(purpose)))), next);
  }

  const hasDiscovery = () => selected.has("panel") || selected.has("client");
  const anyReady = () => (setup.providers ?? []).some(agent => agent.ready);
  const needsWorkspace = () => !!(setup.steps.system && anyReady()
    && !setup.steps.workspace && setup.workspace_available);

  async function refreshDetection() {
    setup = await get("/api/setup/status");
    verification = "";
    if (dialog.open) render();
    await ctx.refresh();
  }

  function agentState(item) {
    if (!item.detected) return t("missing");
    if (item.ready) return t("ready");
    if (item.authenticated === false && item.kind !== "local") return message("installedSignIn");
    if (item.state === "blocked") return message("installedBlocked");
    if (item.authenticated === true) return message("signedInPending");
    return message("installedUnchecked");
  }

  function discover(panel, error) {
    const available = setup.providers ?? [];
    const agent = available.find(item => item.id === providerId)
      ?? available.find(item => item.ready) ?? available.find(item => item.detected) ?? available[0];
    const system = setup.system;
    const options = setup.optional_providers ?? [];
    panel.append(
      h("div", {class: "row"}, h("strong", null, t(steps.system)),
        system && h("span", null, system.platform, " · Python ", system.python_version),
        pill(t(setup.steps.system ? "ready" : "blocked"), setup.steps.system ? "ok" : "warn")),
      !setup.steps.system && h("p", {class: "muted"}, t("setupSystemBlocked")),
      h("p", null, message("oneAgent")),
      h("p", {class: "muted"}, message("cached")));
    const recheck = button(t("recheckDetection"), () => void run(recheck, error, refreshDetection));
    if (agent) {
      const agents = h("select", {value: agent.id, onchange: () => {
        providerId = agents.value;
        verification = "";
        render();
        content.querySelector("select")?.focus();
      }}, available.map(item => h("option", {value: item.id}, agentLabel(item), " · ", agentState(item))));
      const verify = button(t("verify"), () => void run(verify, error, async () => {
        providerId = agent.id;
        const result = await post("/api/setup/providers", {providers: [agent.id]});
        setup = result;
        if (providerId !== agent.id) return;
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
        if (dialog.open) render();
        void ctx.refresh();
      }));
      const install = !agent.detected && agent.install && installAction({refresh: refreshDetection}, agent);
      const agentPage = h("a", {class: "button", href: agentLink(agent.id), onclick: dismiss}, t("openAgents"));
      const hint = !agent.detected ? t("setupAgentMissing", {name: agentLabel(agent)})
        : agent.ready ? t("agentDescReady") : agent.authenticated === false && agent.kind !== "local"
          ? t("setupSignInFirst") : t("agentDescVerify");
      panel.append(field(t(steps.providers), agents), h("p", {class: "muted"}, hint),
        h("div", {class: "row"}, install, agentPage, recheck, agent.detected && agent.checkable && !agent.ready && verify));
    } else {
      panel.append(recheck);
    }
    if (options.length) {
      panel.append(h("details", null, h("summary", null, t("setupOptionalProviders")),
        h("ul", {class: "stack"}, options.map(provider => {
          const plan = provider.install_plan;
          const state = provider.ide_only ? "setupOptionalIdeOnly"
            : !provider.installed ? "setupOptionalMissing"
            : provider.authenticated === true ? "setupOptionalSignedIn"
            : provider.authenticated === false ? "setupOptionalSignIn" : "setupOptionalUnchecked";
          let action;
          if (!provider.installed && plan) {
            action = installAction({refresh: refreshDetection}, {id: provider.id, kind: provider.id, install: plan});
          } else {
            action = h("a", {class: "button", href: agentLink(provider.id), onclick: dismiss}, t("openAgents"));
          }
          return h("li", {class: "row between"}, h("span", null, h("strong", null, agentLabel(provider)), " · ", t(state)),
            action);
        }))));
    }
  }

  function workspace(panel, error) {
    const kind = h("select", {value: workspaceType, onchange: () => { workspaceType = kind.value; }},
      setup.workspace_types.map(value => h("option", {value}, t(value))));
    const choose = button(folder || t("chooseFolder"), () => chooseFolder(value => {
      folder = value;
      if (dialog.open && step === "workspace") {
        choose.textContent = folder;
        save.disabled = false;
      }
    }, folder));
    const save = primary(t("save"), () => void run(save, error, async () => {
      const {workspace} = await post("/api/setup/workspace", {folder, workspace_type: kind.value});
      if (!workspace?.id) throw new Error(t("error"));
      setup = {...setup, steps: {...setup.steps, workspace: true}};
      if (dialog.open && step === "workspace") go("summary");
      void ctx.refresh();
    }), {disabled: !folder});
    panel.append(h("p", null, message("workspaceHint")), choose, field(t("workspaceType"), kind), save);
  }

  function summarize(panel) {
    if (selected.has("client")) {
      panel.append(h("p", null, message("skillHint")),
        h("a", {class: "button", href: "#/settings?tab=integrations", onclick: dismiss}, t("integrations")));
    }
    if (selected.has("panel")) {
      panel.append(h("p", null, message(setup.steps.system && anyReady() && setup.steps.workspace
        ? "panelReady" : "panelPending")));
    }
    if (selected.has("telegram")) {
      panel.append(h("p", null, message("telegramHint")),
        h("a", {class: "button", href: "#/settings?tab=telegram", onclick: dismiss}, t("telegram")));
    }
  }

  function render() {
    const error = errorBox();
    const heading = {
      purpose: message("purpose"), providers: message("discovery"),
      summary: message("nextActions"),
    }[step] ?? t(steps[step]);
    const panel = h("section", {class: "card stack"}, h("h3", {tabindex: "-1"}, heading));
    if (step === "purpose") choosePurposes(panel);
    else if (step === "providers") discover(panel, error);
    else if (step === "workspace") workspace(panel, error);
    else summarize(panel);

    demoStatus.hidden = !demoComplete;
    content.replaceChildren(panel,
      step === "providers" && verification && h("p", {role: "status", class: "wrap"}, verification),
      demoStatus, error, h("div", {class: "row between"},
        h("div", {class: "row"}, button(t("tryDemo"), demo),
          step !== "summary" && button(t("setupLater"), dismiss)),
        h("div", {class: "row"},
          step !== "purpose" && button(t("back"), () => go({
            providers: "purpose", workspace: "providers", summary: hasDiscovery() ? "providers" : "purpose",
          }[step])),
          step === "providers" && primary(t("continue"), () => go(needsWorkspace() ? "workspace" : "summary")),
          step === "workspace" && button(message("skipWorkspace"), () => go("summary")),
          step === "summary" && primary(message("finish"), dismiss))));
  }

  render();
  return dialog;
}
