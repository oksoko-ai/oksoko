import {get, post, tryDemo} from "../api.js";
import {button, errorBox, field, h, pill, primary, run, showDialog, showError} from "../dom.js";
import {locale, t} from "../i18n.js";
import {agentLabel, agentReason, installAction} from "../views/agents.js";
import {agentLink, route} from "../router.js";
import {activeProjectSubmissions, markProjectSubmission, projectSubmissionUnconfirmed,
  projectSubmissionWasRefused} from "../store.js";
import {chooseFolder} from "../views/projects.js";

const steps = {system: "setupSystem", providers: "setupProviders", workspace: "setupWorkspace"};
const dismissedKey = "oksoko.setup.dismissed";
const preferenceKey = "oksoko.setup.choices";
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
  missingAgent: ["The selected account is not ready. Check sign-in and routing.", "Seçili hesap hazır değil. Oturumu ve yönlendirmeyi kontrol edin."],
  missingProject: ["Your account is ready. Choose a project for your first task.", "Hesabınız hazır. İlk görev için bir proje seçin."],
  first: ["Run first read-only task", "İlk salt okunur görevi çalıştır"],
  example: ["Read the README and summarize this project in three sentences. Do not edit files or run project scripts.",
    "README dosyasını okuyup projeyi üç cümlede özetle. Dosyaları değiştirme veya proje betiklerini çalıştırma."],
  real: ["Use a real account", "Gerçek hesap kullan"],
  offline: ["Stay offline", "Çevrimdışı kal"],
  unavailable: ["This account cannot run tasks in this project. Check project routing or quota.", "Bu hesap bu projede görev çalıştıramıyor. Proje yönlendirmesini veya kotayı kontrol edin."],
  accountUnverified: [
    "This profile does not have a verified account identity for a pinned first task. Verify an account in Agents or start a normal task from the project page.",
    "Bu profilde sabitlenmiş ilk görev için doğrulanmış bir hesap kimliği yok. Ajanlar sayfasında bir hesabı doğrulayın veya proje sayfasından normal bir görev başlatın.",
  ],
  skillHint: ["Choose a client profile and preview Skill only, monitoring or task access. No project is required. Applying changes needs confirmation.",
    "Bir istemci profili seçip yalnızca beceri, izleme veya görev erişimini önizleyin. Proje gerekmez. Değişiklikler onayla uygulanır."],
  account: ["Task account", "Görev hesabı"],
  resume: ["Resume setup", "Kuruluma devam et"],
  offlineEnd: ["Offline demo only. Resume setup here when you want to use an account.", "Yalnızca çevrimdışı demo. Hesap kullanmak istediğinizde kuruluma buradan devam edin."],
  clientReady: ["Account and project ready.", "Hesap ve proje hazır."],
  restart: ["Restart the client. Skill discovery and access in the new session are unverified.", "İstemciyi yeniden başlatın. Yeni oturumda beceri keşfi ve erişim doğrulanmadı."],
  monitor: ["Monitoring cannot submit tasks. Check the read-only MCP tools in the new session.", "İzleme görev veremez. Yeni oturumda salt okunur MCP araçlarını kontrol edin."],
  cli: ["Check the Oksoko Skill and local CLI before running this in your client.", "İstemcide çalıştırmadan önce Oksoko becerisini ve yerel CLI’ı kontrol edin."],
  direct: ["MCP cannot select one account. Use the local CLI only. Set PROJECT to the verified absolute path registered for this project ID. Stop if failover can switch accounts.",
    "MCP tek bir hesap seçemez. Yalnızca yerel CLI’ı kullan. PROJECT değişkenini bu proje kimliği için kayıtlı ve doğrulanmış mutlak yola ayarla. Başka hesaba otomatik geçiş mümkünse dur."],
  failover: ["Automatic failover could switch accounts. Choose a project restricted to this account or with automatic failover off.",
    "Otomatik geçiş hesabı değiştirebilir. Yalnızca bu hesaba izin veren veya otomatik geçişi kapalı bir proje seçin."],
  copy: ["Copy first task for the client", "İstemci için ilk görevi kopyala"],
  copied: ["Copied", "Kopyalandı"],
  reply: ["Use only this project and account. Stop if either is unavailable. Return the result here.",
    "Yalnızca bu projeyi ve hesabı kullan. Biri kullanılamıyorsa dur. Sonucu buraya getir."],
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
  if (!initial || (!reopen && route() === "agents")) return;
  if (!reopen && initial.ready) return;
  try {
    if (!reopen && localStorage.getItem(dismissedKey) === setupStateKey(initial)) return;
  } catch {
    // Storage may be unavailable.
  }

  let setup = initial;
  let step = "purpose";
  const selected = new Set();
  let providerId, projectId, offline = false;
  try {
    const saved = JSON.parse(localStorage.getItem(preferenceKey));
    for (const choice of purposes) if (saved?.purposes?.includes(choice)) selected.add(choice);
    providerId = saved?.providerId;
    projectId = saved?.projectId;
    offline = saved?.offline === true;
    if (offline && !reopen) return;
    if (selected.size && (reopen || saved.step === "summary")) {
      step = saved.step === "summary" || !selected.has("client") && !selected.has("panel")
        ? "summary" : saved.step === "workspace" && initial.workspace_available && !initial.steps.workspace
          ? "workspace" : "providers";
    }
  } catch {}
  function remember() {
    try {
      localStorage.setItem(preferenceKey, JSON.stringify({purposes: [...selected], providerId, projectId, step, offline}));
    } catch {}
  }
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
    remember();
    render();
    content.querySelector("h3")?.focus();
  }

  function stayOffline() {
    offline = true;
    remember();
    render();
  }

  function demo() {
    showDemo(() => {
      demoComplete = true;
      demoStatus.hidden = false;
      demoStatus.replaceChildren(message("demoComplete"), " ", button(message("offline"), stayOffline));
    });
  }

  function choosePurposes(panel) {
    const next = primary(t("continue"), () => go(hasDiscovery() ? "providers" : "summary"),
      {disabled: selected.size === 0});
    panel.append(h("p", null, message("oneAgent")), h("strong", null, message("real")),
      h("div", {class: "stack"}, purposes.map(purpose =>
      h("label", {class: "row"}, h("input", {type: "checkbox", checked: selected.has(purpose),
        onchange: event => {
          if (event.currentTarget.checked) selected.add(purpose);
          else selected.delete(purpose);
          remember();
          next.disabled = selected.size === 0;
        }}), message(purpose)))), next);
  }

  const hasDiscovery = () => selected.has("panel") || selected.has("client");
  const chosenAccount = () => setup.providers?.find(agent => agent.id === providerId);
  const accountReady = () => chosenAccount()?.ready;
  const needsWorkspace = () => !!(setup.steps.system && accountReady()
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
    const agent = providerId ? available.find(item => item.id === providerId)
      : available.find(item => item.ready) ?? available.find(item => item.detected) ?? available[0];
    const system = setup.system;
    const options = setup.optional_providers ?? [];
    panel.append(...[
      h("div", {class: "row"}, h("strong", null, t(steps.system)),
        system && h("span", null, system.platform, " · Python ", system.python_version),
        pill(t(setup.steps.system ? "ready" : "blocked"), setup.steps.system ? "ok" : "warn")),
      !setup.steps.system && h("p", {class: "muted"}, t("setupSystemBlocked")),
      h("p", null, message("oneAgent")),
      h("p", {class: "muted"}, message("cached"))].filter(Boolean));
    const recheck = button(t("recheckDetection"), () => void run(recheck, error, refreshDetection));
    if (agent) {
      providerId = agent.id;
      remember();
      const agents = h("select", {value: agent.id, onchange: () => {
        providerId = agents.value;
        remember();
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
    } else if (available.length) {
      const agents = h("select", {onchange: () => {
        providerId = agents.value;
        verification = "";
        remember();
        render();
      }}, h("option", {value: "", disabled: true}, message("missingAgent")),
      available.map(item => h("option", {value: item.id}, agentLabel(item))));
      agents.value = "";
      panel.append(field(t(steps.providers), agents), recheck);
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
      projectId = workspace.id;
      setup = {...setup, steps: {...setup.steps, workspace: true}};
      if (dialog.open && step === "workspace") go("summary");
      void ctx.refresh();
    }), {disabled: !folder});
    panel.append(h("p", null, message("workspaceHint")), choose, field(t("workspaceType"), kind), save);
  }

  async function offerExample(target) {
    const {projects} = await get("/api/projects");
    if (!dialog.open || step !== "summary") return;
    const options = projects.filter(p => p.writable && p.providers.includes(providerId));
    if (!options.length) {
      target.replaceChildren(message("unavailable"), h("a", {class: "button", href: "#/projects", onclick: dismiss}, t("projects")));
      return;
    }
    const select = h("select", {onchange: () => { projectId = select.value; remember(); void check(); }},
      options.map(p => h("option", {value: p.id}, p.name)));
    if (projectId && !options.some(p => p.id === projectId)) {
      select.append(h("option", {value: "", disabled: true}, message("missingProject")));
      select.value = "";
    } else if (projectId) select.value = projectId;
    if (select.value) projectId = select.value;
    remember();
    const action = h("div", {class: "stack", role: "status"});
    target.replaceChildren(field(t("projects"), select), action);
    async function check() {
      const id = select.value;
      if (!id) return action.replaceChildren(message("missingProject"));
      const error = errorBox();
      action.replaceChildren(t("loading"), error);
      try {
        const {agents} = await get("/api/agents/status?project_id=" + encodeURIComponent(id));
        if (select.value !== id || !dialog.open) return;
        const agent = agents.find(a => a.id === providerId);
        if (!agent?.routable) {
          action.replaceChildren(message("unavailable"), h("a", {class: "button", href: agentLink(providerId), onclick: dismiss}, t("openAgents")));
          return;
        }
        const project = options.find(p => p.id === id);
        if (project.auto_failover && project.providers.length > 1) {
          action.replaceChildren(message("failover"));
          return;
        }
        const validPin = value => typeof value === "string" && /^[a-f0-9]{64}$/.test(value);
        if (!validPin(agent.registration) || !validPin(agent.account_binding)) {
          action.replaceChildren(
            message("accountUnverified"),
            h("div", {class: "row"},
              h("a", {class: "button", href: agentLink(providerId), onclick: dismiss}, t("openAgents")),
              h("a", {class: "button", href: "#/projects", onclick: dismiss}, t("projects"))),
          );
          return;
        }
        if (selected.has("client")) {
          const client = h("div", {class: "stack"});
          action.replaceChildren(message("clientReady"), h("strong", null, agentLabel(agent)), client);
          void clientTask(client, project, agent.id, agent.registration, agent.account_binding);
          if (!selected.has("panel")) return;
        } else action.replaceChildren();
        const start = primary(message("first"), () => void run(start, error, async () => {
          if (activeProjectSubmissions.has(id) || projectSubmissionUnconfirmed(id)) {
            action.replaceChildren(t("projectSubmissionUncertain"),
              h("a", {class: "button", href: "#/jobs?" + new URLSearchParams({project: id}), onclick: dismiss}, t("jobs")));
            return;
          }
          activeProjectSubmissions.add(id);
          markProjectSubmission(id, true);
          select.disabled = true;
          try {
            const receipt = await post("/api/jobs", {project_id: id, first_task: true,
              first_registration: agent.registration, first_account_binding: agent.account_binding,
              scope: "read_only", provider: agent.id, prompt: message("example")});
            if (!receipt.id || receipt.status !== "queued") throw new Error(t("error"));
            markProjectSubmission(id, false);
            if (dialog.open && step === "summary") {
              dismiss();
              location.hash = "#/jobs?" + new URLSearchParams({project: id, type: "task", id: receipt.id});
            }
          } catch (problem) {
            if (projectSubmissionWasRefused(problem)) markProjectSubmission(id, false);
            throw problem;
          } finally {
            select.disabled = false;
            activeProjectSubmissions.delete(id);
          }
        }));
        action.append(message("panelReady"), h("strong", null, agentLabel(agent)),
          h("p", null, message("example")), start, error);
      } catch (problem) {
        action.replaceChildren(error);
        showError(error, problem);
      }
    }
    await check();
  }

  function integrationLink() {
    return h("a", {class: "button", href: "#/settings?tab=integrations", onclick: dismiss}, t("integrations"));
  }

  async function clientTask(target, project, account, registration, accountBinding) {
    let choice;
    try { choice = JSON.parse(localStorage.getItem("oksoko.connection")); } catch {}
    if (!choice?.profile || !["skill_only", "multi_project_readonly", "multi_project_workflows"].includes(choice.mode)) return;
    try {
      const data = await get("/api/integrations/clients");
      const current = JSON.parse(localStorage.getItem("oksoko.connection"));
      if (choice.profile !== current?.profile || choice.mode !== current?.mode) return;
      const profile = data.profiles.find(item => item.profile_id === choice.profile);
      const cli = choice.mode === "skill_only";
      if (!profile?.skills.length || !profile.skills.every(item => item.status === "current") ||
          profile.mcp.status === "blocked" ||
          (!cli && (profile.mcp.status !== "current" || profile.mcp.mode !== choice.mode))) return;
      target.append(h("strong", null, choice.profile), h("p", null, message("restart")));
      if (choice.mode === "multi_project_readonly") {
        target.append(message("monitor"));
        return;
      }
      if (!/^[a-zA-Z0-9][a-zA-Z0-9_.-]*$/.test(account)
          || !/^[a-f0-9]{64}$/.test(registration || "")
          || !/^[a-f0-9]{64}$/.test(accountBinding || "")) {
        target.append(message("accountUnverified"),
          h("a", {class: "button", href: agentLink(providerId), onclick: dismiss}, t("openAgents")));
        return;
      }
      const binding = " --first-registration " + registration;
      const accountPin = " --first-account-binding " + accountBinding;
      const storageKey = "oksoko.firstTask." + JSON.stringify([project.id, account, registration, accountBinding, message("example")]);
      let key = localStorage.getItem(storageKey);
      if (!/^first-[a-f0-9]{8}(-[a-f0-9]{4}){3}-[a-f0-9]{12}$/.test(key)) {
        key = "first-" + crypto.randomUUID();
        localStorage.setItem(storageKey, key);
      }
      const prompt = [message("direct"), t("projects") + " · " + project.id, message("account") + " · " + account,
        `oksoko --project "$PROJECT" --json run --mode solo --scope read_only --agent ${account} --first-task --idempotency-key ${key}${binding}${accountPin} "${message("example")}"`,
        message("reply")].join("\n");
      const draft = h("textarea", {readonly: true, rows: 5, value: prompt, "aria-label": message("copy")});
      const copyTask = primary(message("copy"), async () => {
        try {
          await navigator.clipboard.writeText(prompt);
          copyTask.textContent = message("copied");
        } catch { draft.focus(); draft.select(); }
      });
      target.append(h("p", null, message("cli")), draft, copyTask);
    } catch (problem) {
      target.replaceChildren(h("p", {class: "error"}, problem.message));
    }
  }

  function summarize(panel) {
    if (hasDiscovery()) {
      const account = chosenAccount();
      if (!setup.steps.system) panel.append(h("p", null, t("setupSystemBlocked")));
      else if (!accountReady()) {
        const signIn = account?.detected && account.authenticated === false && account.kind !== "local";
        panel.append(h("p", null, account && [agentLabel(account), " · ", agentState(account), ". "],
          signIn ? t("setupSignInFirst") : message("missingAgent")),
          signIn ? h("a", {class: "button primary", href: agentLink(providerId), onclick: dismiss}, t("openAgents"))
            : primary(t("setupProviders"), () => go("providers")));
      } else if (!setup.steps.workspace) panel.append(h("p", null, message("missingProject")),
        setup.workspace_available ? primary(t("chooseFolder"), () => go("workspace"))
          : h("a", {class: "button primary", href: "#/projects", onclick: dismiss}, t("projects")));
      else {
        const target = h("div", {class: "stack"}, t("loading"));
        panel.append(target);
        void offerExample(target).catch(problem => showError(target, problem));
      }
    }
    if (selected.has("client")) {
      const hint = h("p", null, message("skillHint"));
      if (accountReady() && setup.steps.workspace && setup.steps.system) panel.append(hint, integrationLink());
      else panel.append(h("details", null, h("summary", null, t("integrations")), hint, integrationLink()));
    }
    if (selected.has("telegram")) {
      panel.append(h("p", null, message("telegramHint")),
        h("a", {class: "button", href: "#/settings?tab=telegram", onclick: dismiss}, t("telegram")));
    }
  }

  function render() {
    const error = errorBox();
    if (offline) {
      content.replaceChildren(h("section", {class: "card stack"}, h("h3", null, message("offline")),
        h("p", null, message("offlineEnd")), button(t("tryDemo"), demo),
        primary(message("resume"), () => { offline = false; go(step); }), button(message("finish"), dismiss)));
      return;
    }
    const heading = {
      purpose: message("purpose"), providers: message("discovery"),
      summary: message("nextActions"),
    }[step] ?? t(steps[step]);
    const panel = h("section", {class: "card stack"}, h("h3", {tabindex: "-1"}, heading));
    if (step === "purpose") choosePurposes(panel);
    else if (step === "providers") discover(panel, error);
    else if (step === "workspace") workspace(panel, error);
    else summarize(panel);
    if (selected.has("client") && ["workspace", "providers"].includes(step)) {
      panel.append(h("details", null, h("summary", null, t("integrations")), message("skillHint"), integrationLink()));
    }

    demoStatus.hidden = !demoComplete;
    content.replaceChildren(...[panel,
      step === "providers" && verification && h("p", {role: "status", class: "wrap"}, verification),
      demoStatus, error, h("div", {class: "row between"},
        h("div", {class: "row"}, button(t("tryDemo"), demo),
          !demoComplete && button(message("offline"), stayOffline),
          step !== "summary" && button(t("setupLater"), dismiss)),
        h("div", {class: "row"},
          step !== "purpose" && button(t("back"), () => go({
            providers: "purpose", workspace: "providers", summary: hasDiscovery() ? "providers" : "purpose",
          }[step])),
          step === "providers" && primary(t("continue"), () => go(needsWorkspace() ? "workspace" : "summary")),
          step === "workspace" && button(message("skipWorkspace"), () => go("summary")),
          step === "summary" && button(message("finish"), dismiss)))].filter(Boolean));
  }

  render();
  return dialog;
}
