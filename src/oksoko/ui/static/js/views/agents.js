import {get, post, remove} from "../api.js";
import {button, copper, empty, errorBox, field, h, pill, primary, run, showDialog, showError} from "../dom.js";
import {locale, t} from "../i18n.js";
import {quotaRing, svgIcon} from "../icons.js";

const oauthHosts = {
  codex: ["auth.openai.com"],
  claude: ["claude.ai", "console.anthropic.com"],
  agy: ["accounts.google.com"],
  grok: ["accounts.x.ai"],
  kimi: ["www.kimi.ai", "kimi.ai", "www.kimi.com", "kimi.com"],
};
// Clean multi-account profiles exist only for these; grok and kimi sign in to the default account.
const accountKinds = ["codex", "claude", "agy"];

const displayNames = {
  claude: "Claude",
  codex: "Codex",
  agy: "Antigravity",
  gemini: "Gemini CLI",
  "gemini-api": "Gemini API",
  kimi: "Kimi Code",
  grok: "Grok",
  deepseek: "DeepSeek",
  qwen: "Qwen Code",
  aider: "Aider",
  openrouter: "OpenRouter",
  ollama: "Ollama",
  opencode: "OpenCode",
};

const installManagers = new Map([
  ["winget", "WinGet"],
  ["homebrew", "Homebrew"],
  ["npm", "npm"],
  ["uv", "uv"],
]);

const statusDescriptions = {
  ready: "agentDescReady",
  signInRequired: "agentDescSignIn",
  confirmSubscription: "agentDescBilling",
  conflict: "agentDescConflict",
  notAllowed: "agentDescNotAllowed",
  exhausted: "agentDescExhausted",
  missing: "agentDescMissing",
  notConfigured: "agentDescNotConfigured",
  needsVerification: "agentDescVerify",
};

export function agentLabel(agent) {
  return agent.label || (displayNames[agent.id] ?? agent.id);
}

export function agentStatus(agent) {
  if (agent.configurable && !agent.install && agent.state === "missing") return ["notConfigured", "neutral"];
  if (agent.reason === "settings_override") return ["conflict", "warn"];
  if (agent.state === "missing") return ["missing", "neutral"];
  if (agent.state === "sign_in" || agent.reason === "sign_in_required" || agent.quota?.status === "auth_required") {
    return ["signInRequired", "warn"];
  }
  if (agent.can_acknowledge_billing && agent.reason === "billing_unverified") return ["confirmSubscription", "warn"];
  if (agent.quota?.status === "exhausted" || (Number.isFinite(agent.quota?.remaining_pct) && agent.quota.remaining_pct <= 0)) {
    return ["exhausted", "danger"];
  }
  if (agent.state === "blocked" && agent.admitted && !agent.reason) return ["notAllowed", "info"];
  if (agent.state === "blocked") return ["conflict", "warn"];
  return agent.ready ? ["ready", "ok"] : ["needsVerification", "info"];
}

export function agentPill(agent, includeName = false) {
  if (agent.enabled === false) {
    return pill((includeName ? agentLabel(agent) + " · " : "") + t("agentPaused"), "neutral");
  }
  const [key, tone] = agentStatus(agent);
  const name = agentLabel(agent);
  if (includeName && Number.isFinite(agent.quota?.remaining_pct)) {
    if (key === "ready") {
      const readyTone = agent.quota.remaining_pct <= 15 ? "warn" : tone;
      return pill(`${name} %${Math.round(agent.quota.remaining_pct)}`, readyTone);
    }
    if (key === "exhausted") {
      return pill(`${name} %${Math.round(agent.quota.remaining_pct)}`, "danger");
    }
  }
  return pill((includeName ? name + " · " : "") + t(key), tone);
}

function oauthLink(raw, kind) {
  try {
    const url = new URL(raw);
    if (url.protocol === "https:" && !url.username && !url.password && !url.port &&
        oauthHosts[kind]?.includes(url.hostname)) {
      return h("a", {class: "button copper", href: url.href, target: "_blank", rel: "noopener noreferrer"},
        svgIcon("external", 16), t("openSignIn"));
    }
  } catch {
    return null;
  }
  return null;
}

function signIn(ctx, kind, profile, start = async () => profile) {
  const path = "/api/agents/signin";
  const error = errorBox();
  const status = h("p", {role: "status"}, t("signInWaiting"));
  const connection = h("div", {class: "stack tight"});
  const code = h("input", {required: true, maxlength: "512", autocomplete: "off", spellcheck: "false"});
  const submit = copper(t("submitCode"), null, {type: "submit"});
  const form = h("form", {class: "stack tight", hidden: true, onsubmit: event => {
    event.preventDefault();
    void run(submit, error, async () => {
      showFlow(await post(flowPath + "/code", {code: code.value.trim()}));
      code.value = "";
    });
  }}, field(t("deviceCode"), code), submit);
  const cancel = button(t("cancel"), () => void run(cancel, error, async () => {
    if (flowPath && pending) await remove(flowPath);
    pending = false;
    dialog.close();
  }));
  const dialog = showDialog(t("signIn"), h("div", {class: "stack"}, status, connection, form, error, cancel));
  let flowPath = "";
  let pending = true;
  let timer;
  let credentials = "";
  dialog.addEventListener("close", () => {
    clearTimeout(timer);
    if (flowPath && pending && !ctx.sessionSignal.aborted) void remove(flowPath).catch(() => {});
  });
  function showFlow(flow) {
    if (!dialog.open) return;
    pending = flow.state === "pending";
    status.textContent = t(pending ? "signInWaiting" : flow.state === "completed" ? "ready" : flow.state);
    const signature = JSON.stringify([flow.url, flow.code, pending]);
    if (signature !== credentials) {
      credentials = signature;
      const link = pending && oauthLink(flow.url, kind);
      connection.replaceChildren(...[link, pending && flow.code &&
        h("p", null, t("deviceCode"), " · ", h("code", null, flow.code))].filter(Boolean));
      form.hidden = !link || Boolean(flow.code);
    }
    cancel.hidden = !pending;
  }
  async function poll() {
    if (!dialog.open || !pending) return;
    try {
      showFlow(await get(flowPath));
      if (!pending) void ctx.refresh();
    } catch (problem) {
      if (problem.name !== "AbortError") showError(error, problem);
      if (problem.status === 404) pending = false;
    }
    if (pending && dialog.open) timer = setTimeout(poll, 1600);
  }
  void (async () => {
    try {
      const selected = await start();
      if (!dialog.open) return;
      const flow = await post(path, {provider: kind, ...(selected ? {profile: selected} : {})});
      flowPath = path + "/" + encodeURIComponent(flow.flow_id);
      if (!dialog.open) {
        if (!ctx.sessionSignal.aborted) await remove(flowPath);
        return;
      }
      showFlow(flow);
      void poll();
    } catch (problem) {
      if (dialog.open) {
        status.textContent = "";
        showError(error, problem);
      }
    }
  })();
}

function countdown(value) {
  if (!value) return "";
  const minutes = Math.max(0, Math.ceil((Date.parse(value) - Date.now()) / 60000));
  if (!Number.isFinite(minutes)) return "";
  const format = new Intl.NumberFormat(locale.lang, {style: "unit", unit: minutes < 60 ? "minute" : "hour"});
  return t("quotaReset", {time: format.format(minutes < 60 ? minutes : Math.ceil(minutes / 60))});
}

function agentCard(ctx, agent) {
  const [status, tone] = agentStatus(agent);
  const error = errorBox();
  const paused = agent.enabled === false;
  const remaining = agent.quota?.remaining_pct;
  const hasQuota = Number.isFinite(remaining);
  const lastReading = hasQuota && (agent.kind === "claude" || agent.quota.status === "stale");
  const ringTone = paused ? "neutral" : status === "exhausted" ? "danger" : hasQuota && remaining <= 15 ? "warn" : tone;
  const toggle = button(t(paused ? "agentEnable" : "agentPause"), () => void run(toggle, error, async () => {
    await post(`/api/agents/${encodeURIComponent(agent.id)}/toggle`, {enabled: paused});
    await ctx.refresh();
  }));

  const verify = primary(t("verify"), () => void run(verify, error, async () => {
    await post("/api/onboarding/verify", {providers: [agent.id]});
    await ctx.refresh();
  }), {disabled: !agent.checkable});

  let action = verify;
  let extra = null;
  if (status === "missing" && agent.install) {
    action = installAction(ctx, agent);
  } else if (status === "notConfigured" && !agent.checkable) {
    action = null;
  } else if (status === "signInRequired" && oauthHosts[agent.kind]) {
    action = copper(t("signInOneClick"), () => signIn(ctx, agent.kind, agent.id === agent.kind ? undefined : agent.id));
  } else if (agent.reason === "settings_override" && accountKinds.includes(agent.kind)) {
    action = copper(t("cleanProfile"), () => createAccount(ctx, agent.kind));
  } else if (status === "notAllowed") {
    action = h("a", {class: "button copper", href: "#/settings?tab=routing"}, t("openRouting"));
  } else if (status === "confirmSubscription") {
    const confirmed = h("input", {type: "checkbox", onchange: () => { acknowledge.disabled = !confirmed.checked; }});
    const acknowledge = copper(t("confirmSubscription"), () => {
      void run(acknowledge, error, async () => {
        await post("/api/agents/billing-ack", {profile: agent.id, binding: agent.billing_binding, confirmed: confirmed.checked});
        await ctx.refresh();
      });
    }, {disabled: true});
    extra = h("label", {class: "row muted"}, confirmed, t("billingCheck"));
    action = acknowledge;
  } else if (status === "ready") {
    const refreshBtn = button([svgIcon("refresh", 15), t("refresh")], () => void run(refreshBtn, error, async () => {
      await post("/api/onboarding/verify", {providers: [agent.id]});
      await post("/api/quota", {}).catch(problem => { if (problem.status !== 409) throw problem; });
      await ctx.refresh();
    }), {disabled: !agent.checkable});
    action = refreshBtn;
  }

  const reset = agent.quota?.reset_at;
  const resetLabel = countdown(reset);
  const meta = resetLabel
    ? h("time", {datetime: reset, class: "agent-card-meta", "data-reset": reset}, resetLabel)
    : h("span", {class: "agent-card-meta"}, lastReading
      ? t("quotaLastReadingPct", {pct: new Intl.NumberFormat(locale.lang, {style: "percent"}).format(remaining / 100)})
      : t(hasQuota ? "quotaResetReady" : "quotaUnknown"));
  const reverify = status === "signInRequired" && oauthHosts[agent.kind] && agent.checkable ? verify : null;
  const configure = agent.configurable && button(t("configureAgent"), () => configureAdapter(ctx, agent));
  const revoke = agent.billing_acknowledged && button(t("billingRevoke"), () =>
    confirmAgentAction(ctx, "billingRevoke", "billingRevokeHint", agent,
      () => post("/api/agents/billing-revoke", {profile: agent.id})));
  const deleteProfile = agent.removable && button(t("removeProfile"), () =>
    confirmAgentAction(ctx, "removeProfile", "removeProfileHint", agent,
      () => remove(`/api/agents/profiles/${encodeURIComponent(agent.id)}`, {confirmed: true})));

  return h("article", {class: paused ? "card agent-card paused" : "card agent-card"},
    h("div", {class: "agent-card-top"},
      h("div", {class: "agent-card-info"},
        h("div", null, agentPill(agent)),
        h("h2", {class: "agent-card-title"}, agentLabel(agent)),
        h("p", {class: "agent-card-desc"}, t(paused ? "agentDescPaused" : statusDescriptions[status] ?? "agentDescVerify"))),
      hasQuota && quotaRing(remaining, ringTone, t(lastReading ? "quotaLastReading" : "quota"))),
    extra,
    error,
    h("div", {class: "agent-card-footer"}, meta, h("div", {class: "row"},
      action, reverify, configure, toggle, revoke, deleteProfile)));
}

function confirmAgentAction(ctx, title, prompt, agent, execute) {
  const error = errorBox();
  const confirm = copper(t(title), () => void run(confirm, error, async () => {
    await execute();
    dialog.close();
    await ctx.refresh();
  }));
  const dialog = showDialog(t(title), h("div", {class: "stack"},
    h("p", null, t(prompt, {name: agentLabel(agent)})),
    error, h("div", {class: "row"}, button(t("cancel"), () => dialog.close()), confirm)));
}

export function installAction(ctx, agent) {
  if (installManagers.has(agent.install.method)) {
    return copper(t("installCli"), () => installCli(ctx, agent));
  }
  return h("a", {class: "button", href: agent.install.url, target: "_blank", rel: "noopener noreferrer"},
    svgIcon("external", 15), t("installGuide"));
}

// The official publisher package is installed only after the person confirms the exact command.
export function installCli(ctx, agent) {
  const plan = agent.install;
  const manager = installManagers.get(plan.method) ?? plan.method;
  const path = `/api/agents/${encodeURIComponent(agent.kind)}/install`;
  const error = errorBox();
  const status = h("p", {role: "status"});
  const confirmed = h("input", {type: "checkbox", onchange: () => { start.disabled = !confirmed.checked; }});
  const start = copper(t("installNow"), () => void run(start, error, async () => {
    show(await post(path, {confirmed: confirmed.checked}));
    void poll();
  }), {disabled: true});
  const consent = h("div", {class: "stack tight"},
    h("p", null, t("installSource", {package: plan.package, publisher: plan.publisher, manager})),
    h("code", {class: "wrap"}, plan.command),
    h("label", {class: "row muted"}, confirmed, t("installConfirm")), start);
  const dialog = showDialog(t("installTitle", {name: agentLabel(agent)}),
    h("div", {class: "stack"}, consent, status, error));
  let timer;
  dialog.addEventListener("close", () => clearTimeout(timer));
  function show(job) {
    consent.hidden = job.state === "running" || job.state === "succeeded";
    status.textContent = job.state === "idle" ? "" : t("install_" + job.state);
    if (job.state === "failed") showError(error, new Error(job.output || t("install_failed")));
    return job.state;
  }
  async function poll() {
    if (!dialog.open) return;
    try {
      const state = show(await get(path));
      if (state === "running") {
        timer = setTimeout(poll, 2000);
      } else if (state === "succeeded") {
        if (agent.kind !== "ollama") await post("/api/onboarding/verify", {providers: [agent.id]}).catch(() => {});
        await ctx.refresh();
      }
    } catch (problem) {
      if (problem.name !== "AbortError") showError(error, problem);
    }
  }
  if (!plan.state || show(plan) === "running") void poll();
}

// Each account gets its own clean profile, then the same verified sign-in flow as the cards.
function createAccount(ctx, kind, options = {}) {
  signIn(ctx, kind, undefined, async () =>
    (await post("/api/agents/profiles/create-clean", {provider: kind, ...options})).name);
}

function addAccountDialog(ctx) {
  const provider = h("select", null,
    accountKinds.map(kind => h("option", {value: kind}, displayNames[kind] ?? kind)));
  const name = h("input", {maxlength: 31, autocomplete: "off", spellcheck: "false"});
  const label = h("input", {maxlength: 64});
  const setNamePattern = () => {
    name.placeholder = provider.value + "-work";
    name.pattern = provider.value + "-[a-z0-9][a-z0-9\\-]{0,23}";
  };
  provider.addEventListener("change", setNamePattern);
  setNamePattern();
  const form = h("form", {class: "stack", onsubmit: event => {
    event.preventDefault();
    dialog.close();
    createAccount(ctx, provider.value, {
      ...(name.value && {name: name.value}),
      ...(label.value.trim() && {label: label.value.trim()}),
    });
  }}, h("p", {class: "muted"}, t("addAccountHint")),
  field(t("profileProvider"), provider), field(t("profileName"), name), field(t("profileLabel"), label),
  copper(t("addAccount"), null, {type: "submit"}));
  const dialog = showDialog(t("addAccount"), form);
}

function configureAdapter(ctx, agent) {
  const path = "/api/agents/adapter-config";
  const local = agent.id === "ollama";
  const error = errorBox();
  const loading = h("p", {role: "status"}, t("loading"));
  const input = (name, props) => [name, h("input", {autocomplete: "off", spellcheck: "false", ...props})];
  const controls = Object.fromEntries([
    input("model", {required: true, maxlength: 256}),
    ...(local ? [
      input("base_url", {type: "url", required: true}),
      input("max_concurrency", {type: "number", min: 1, max: 1024, required: true}),
      input("max_model_memory_gb", {type: "number", min: 0.01, step: "any"}),
    ] : [input("api_key_env", {required: true, maxlength: 128, pattern: "[A-Z_][A-Z0-9_]*"})]),
  ]);
  const save = copper(t("save"), null, {type: "submit"});
  const form = h("form", {class: "stack", hidden: true, onsubmit: event => {
    event.preventDefault();
    void run(save, error, async () => {
      const settings = {provider: agent.id};
      for (const [name, control] of Object.entries(controls)) {
        if (control.type === "number") {
          if (control.value) settings[name] = control.valueAsNumber;
        } else {
          settings[name] = control.value.trim();
        }
      }
      await post(path, settings);
      dialog.close();
      await ctx.refresh();
    });
  }}, h("p", {class: "muted"}, t(local ? "ollamaConfigHint" : "apiConfigHint")),
  Object.entries(controls).map(([name, control]) => field(t("adapterField_" + name), control)), save);
  const dialog = showDialog(t("configureAgentTitle", {name: agentLabel(agent)}),
    h("div", {class: "stack"}, loading, form, error));
  void get(path).then(({adapters}) => {
    if (!dialog.open) return;
    for (const [name, control] of Object.entries(controls)) control.value = adapters[agent.id][name] ?? "";
    loading.hidden = true;
    form.hidden = false;
  }).catch(problem => {
    loading.hidden = true;
    if (dialog.open && problem.name !== "AbortError") showError(error, problem);
  });
}

function diagnostics() {
  const status = h("p", {role: "status"}, t("loading"));
  const error = errorBox();
  const content = h("div", {class: "stack"});
  const dialog = showDialog(t("diagnostics"), h("div", {class: "stack"}, status, content, error));
  const group = (key, rows) => h("section", {class: "stack tight"}, h("h3", null, t(key)),
    h("ul", null, rows.map(row => h("li", {class: "wrap"}, row))));
  void get("/api/system/doctor").then(({host, tools, store, providers}) => {
    if (!dialog.open) return;
    status.hidden = true;
    content.append(
      group("diagnosticsHost", [`${host.os} · ${host.arch}`, `Python ${host.python_version}`]),
      group("diagnosticsStore", [t(store.read_only ? "diagnosticsReadOnly" : "diagnosticsWritable"),
        t("diagnosticsWorkspaces", {count: store.workspaces})]),
      group("diagnosticsTools", Object.entries(tools).map(([name, item]) =>
        [displayNames[name] ?? name, " · ", item.path || t(item.status === "ide_only" ? "diagnosticsIdeOnly" : "missing")])),
      group("diagnosticsAuth", providers.map(item =>
        [agentLabel({id: item.name}), " · ", t(item.authenticated === true ? "diagnosticsSignedIn"
          : item.authenticated === false ? "signInRequired" : "diagnosticsUnchecked")])));
  }).catch(problem => {
    status.hidden = true;
    if (dialog.open && problem.name !== "AbortError") showError(error, problem);
  });
}

function telegramShortcutCard() {
  return h("article", {class: "card agent-card telegram-shortcut"},
    h("div", {class: "agent-card-top"},
      h("div", {class: "agent-card-info"},
        h("div", null, pill(t("telegramNotConnected"), "neutral")),
        h("h2", {class: "agent-card-title"}, t("telegramCardTitle")),
        h("p", {class: "agent-card-desc"}, t("telegramCardDesc"))),
      h("div", {class: "telegram-shortcut-icon", "aria-hidden": "true"}, svgIcon("qr", 24))),
    h("div", {class: "agent-card-footer"},
      h("span", {class: "agent-card-meta"}, "Telegram"),
      h("a", {class: "button copper", href: "#/settings?tab=telegram"},
        svgIcon("qr", 16), t("connectWithQr"))));
}

// Remembers whether Ollama answered so re-rendering the card on every agent-status
// refresh does not re-probe (and log a 503) while Ollama is absent.
let ollamaReachable = null;

function ollamaCard(ctx, plan) {
  const error = errorBox();
  const list = h("ul", {hidden: true});
  const agent = {id: "ollama", kind: "ollama", install: plan};
  const install = plan && installAction(ctx, agent);
  if (install) install.hidden = plan.state !== "running";
  async function findModels(showList) {
    try {
      const {models} = await get("/api/setup/ollama/models");
      ollamaReachable = true;
      if (install) install.hidden = true;
      if (!showList) return;
      list.replaceChildren(...(models.length ? models.map(model => h("li", null, model.name,
        model.providers?.length ? " · " + model.providers.join(", ") : "")) : [h("li", null, t("noModels"))]));
      list.hidden = false;
    } catch (problem) {
      if (problem.status === 503) ollamaReachable = false;
      if (install && problem.status === 503) install.hidden = false;
      if (showList) throw problem;
    }
  }
  if (ollamaReachable === null) void findModels(false);
  else if (install) install.hidden = ollamaReachable;
  const discover = button([svgIcon("refresh", 15), t("discover")],
    () => void run(discover, error, () => findModels(true)));
  return h("article", {class: "card agent-card"},
    h("div", {class: "agent-card-top"},
      h("div", {class: "agent-card-info"},
        h("h2", {class: "agent-card-title"}, t("ollama")))),
    list, error,
    h("div", {class: "agent-card-footer"},
      h("div", {class: "row"}, discover,
        button(t("configureAgent"), () => configureAdapter({...ctx, refresh: async () => {
          await ctx.refresh();
          await findModels(false);
        }}, agent)), install)));
}

export function mountAgents(ctx) {
  const cards = h("div", {class: "agent-grid"}, empty(t("loading")));
  const optionalCards = h("div", {class: "agent-grid"});
  const optional = h("section", {class: "stack", hidden: true, "aria-labelledby": "optional-providers-heading"},
    h("h2", {id: "optional-providers-heading"}, t("optionalProviders")), optionalCards);
  const clock = h("p", {class: "muted", hidden: true}, t("clockSkew"));
  const quickChat = h("div", {class: "quick-chat-bar"},
    h("div", {class: "quick-chat-copy"}, svgIcon("spark", 18), h("span", null, t("quickChatPrompt"))),
    h("a", {class: "button copper", href: "#/chat"}, t("goToChat"), svgIcon("arrowRight", 16)));
  ctx.stage.append(h("section", {class: "view"},
    h("header", {class: "view-header"},
      h("div", null, h("h1", null, t("agents")), h("p", {class: "view-subtitle"}, t("agentsSubtitle"))),
      h("div", {class: "row"}, button(t("diagnostics"), diagnostics),
        primary(t("addAccount"), () => addAccountDialog(ctx)))),
    clock, cards, optional, quickChat));
  let signature;
  return {
    update({agents, clockSkew, telegramConfigured, ollamaInstall}) {
      if (!agents) return;
      const next = JSON.stringify([agents, telegramConfigured, ollamaInstall]);
      if (signature !== next) {
        signature = next;
        const providers = agents.filter(agent => agent.id !== "ollama");
        const primaryCards = providers.filter(agent => agent.state !== "missing").map(agent => agentCard(ctx, agent));
        if (telegramConfigured === false) primaryCards.push(telegramShortcutCard());
        cards.replaceChildren(...primaryCards);
        cards.hidden = primaryCards.length === 0;
        optionalCards.replaceChildren(
          ...providers.filter(agent => agent.state === "missing").map(agent => agentCard(ctx, agent)),
          ollamaCard(ctx, ollamaInstall));
        optional.hidden = false;
      }
      clock.hidden = !clockSkew;
      for (const grid of [cards, optionalCards]) {
        for (const timer of grid.querySelectorAll("[data-reset]")) timer.textContent = countdown(timer.dataset.reset);
      }
    },
  };
}
