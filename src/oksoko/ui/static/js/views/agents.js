import {get, post, remove} from "../api.js";
import {button, copper, empty, errorBox, field, h, pill, primary, run, showDialog, showError} from "../dom.js";
import {locale, t} from "../i18n.js";
import {quotaRing, svgIcon} from "../icons.js";

const oauthHosts = {
  codex: ["auth.openai.com"],
  claude: ["claude.ai", "console.anthropic.com"],
  agy: ["accounts.google.com"],
};

const displayNames = {
  claude: "Claude",
  codex: "Codex",
  agy: "Antigravity",
  gemini: "Gemini CLI",
  "gemini-api": "Gemini API",
  kimi: "Kimi Code",
  deepseek: "DeepSeek",
  qwen: "Qwen Code",
  aider: "Aider",
  openrouter: "OpenRouter",
  ollama: "Ollama",
  opencode: "OpenCode",
};

const statusDescriptions = {
  ready: "agentDescReady",
  signInRequired: "agentDescSignIn",
  confirmSubscription: "agentDescBilling",
  conflict: "agentDescConflict",
  notAllowed: "agentDescNotAllowed",
  exhausted: "agentDescExhausted",
  missing: "agentDescMissing",
  needsVerification: "agentDescVerify",
};

export function agentLabel(agent) {
  return displayNames[agent.id] ?? agent.id;
}

export function agentStatus(agent) {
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
  const code = h("input", {required: true, maxlength: "256", autocomplete: "off", spellcheck: "false"});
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
  if (status === "missing" && ["winget", "homebrew"].includes(agent.install?.method)) {
    action = copper(t("installCli"), () => installCli(ctx, agent));
  } else if (status === "missing" && agent.install?.url) {
    action = h("a", {class: "button", href: agent.install.url, target: "_blank", rel: "noopener noreferrer"},
      svgIcon("external", 15), t("installPage"));
  } else if (status === "signInRequired" && oauthHosts[agent.kind]) {
    action = copper(t("signInOneClick"), () => signIn(ctx, agent.kind, agent.id === agent.kind ? undefined : agent.id));
  } else if (agent.reason === "settings_override" && oauthHosts[agent.kind]) {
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

  return h("article", {class: paused ? "card agent-card paused" : "card agent-card"},
    h("div", {class: "agent-card-top"},
      h("div", {class: "agent-card-info"},
        h("div", null, agentPill(agent)),
        h("h2", {class: "agent-card-title"}, agentLabel(agent)),
        h("p", {class: "agent-card-desc"}, t(paused ? "agentDescPaused" : statusDescriptions[status] ?? "agentDescVerify"))),
      hasQuota && quotaRing(remaining, ringTone, t(lastReading ? "quotaLastReading" : "quota"))),
    extra,
    error,
    h("div", {class: "agent-card-footer"}, meta, h("div", {class: "row"}, action, toggle)));
}

// The official publisher package is installed only after the person confirms the exact command.
export function installCli(ctx, agent) {
  const plan = agent.install;
  const manager = plan.method === "homebrew" ? "Homebrew" : "WinGet";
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
        await post("/api/onboarding/verify", {providers: [agent.id]}).catch(() => {});
        await ctx.refresh();
      }
    } catch (problem) {
      if (problem.name !== "AbortError") showError(error, problem);
    }
  }
  if (!plan.state || show(plan) === "running") void poll();
}

// Each account gets its own clean profile, then the same verified sign-in flow as the cards.
function createAccount(ctx, kind) {
  signIn(ctx, kind, undefined, async () =>
    (await post("/api/agents/profiles/create-clean", {provider: kind})).name);
}

function addAccountDialog(ctx) {
  const choices = Object.keys(oauthHosts).map(kind => button(displayNames[kind] ?? kind, () => {
    dialog.close();
    createAccount(ctx, kind);
  }));
  const dialog = showDialog(t("addAccount"), h("div", {class: "stack"},
    h("p", {class: "muted"}, t("addAccountHint")),
    h("div", {class: "row"}, ...choices)));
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

function ollamaCard() {
  const error = errorBox();
  const list = h("ul", {hidden: true});
  const discover = button([svgIcon("refresh", 15), t("discover")], () => void run(discover, error, async () => {
    const {models} = await get("/api/setup/ollama/models");
    list.replaceChildren(...(models.length ? models.map(model => h("li", null, model.name,
      model.providers?.length ? " · " + model.providers.join(", ") : "")) : [h("li", null, t("noModels"))]));
    list.hidden = false;
  }));
  return h("article", {class: "card agent-card"},
    h("div", {class: "agent-card-top"},
      h("div", {class: "agent-card-info"},
        h("div", null, pill("Local", "info")),
        h("h2", {class: "agent-card-title"}, t("ollama")))),
    list, error,
    h("div", {class: "agent-card-footer"},
      h("span", {class: "agent-card-meta"}, "Ollama"),
      discover));
}

export function mountAgents(ctx) {
  const cards = h("div", {class: "agent-grid"}, empty(t("loading")));
  const localModels = ollamaCard();
  const clock = h("p", {class: "muted", hidden: true}, t("clockSkew"));
  const quickChat = h("div", {class: "quick-chat-bar"},
    h("div", {class: "quick-chat-copy"}, svgIcon("spark", 18), h("span", null, t("quickChatPrompt"))),
    h("a", {class: "button copper", href: "#/chat"}, t("goToChat"), svgIcon("arrowRight", 16)));
  ctx.stage.append(h("section", {class: "view"},
    h("header", {class: "view-header"},
      h("div", null, h("h1", null, t("agents")), h("p", {class: "view-subtitle"}, t("agentsSubtitle"))),
      primary(t("addAccount"), () => addAccountDialog(ctx))),
    clock, cards, quickChat));
  let signature;
  return {
    update({agents, clockSkew, telegramConfigured}) {
      if (!agents) return;
      const next = JSON.stringify([agents, telegramConfigured]);
      if (signature !== next) {
        signature = next;
        const extras = [telegramConfigured === false && telegramShortcutCard(), localModels].filter(Boolean);
        cards.replaceChildren(...agents.map(agent => agentCard(ctx, agent)), ...extras);
      }
      clock.hidden = !clockSkew;
      for (const timer of cards.querySelectorAll("[data-reset]")) timer.textContent = countdown(timer.dataset.reset);
    },
  };
}
