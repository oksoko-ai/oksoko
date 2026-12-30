import {get, post, remove} from "../api.js";
import {button, connectionBanner, copper, empty, errorBox, field, h, pill, primary, run, showDialog, showError} from "../dom.js";
import {dateLabel, hasTranslation, locale, percentLabel, t} from "../i18n.js";
import {quotaRing, svgIcon} from "../icons.js";
import {agentLink, routeParam} from "../router.js";
import {store} from "../store.js";
import {reviewRouting} from "./projects.js";

const oauthHosts = {
  codex: ["auth.openai.com"],
  claude: ["claude.ai", "console.anthropic.com"],
  agy: ["accounts.google.com"],
  grok: ["accounts.x.ai"],
  kimi: ["www.kimi.ai", "kimi.ai", "www.kimi.com", "kimi.com"],
};
// Clean multi-account profiles exist only for these; grok and kimi sign in to the default account.
const accountKinds = ["codex", "claude", "agy"];
export const starterAgents = ["claude", "codex", "agy"];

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
  blocked: "agentDescBlocked",
  notAllowed: "agentDescNotAllowed",
  exhausted: "agentDescExhausted",
  missing: "agentDescMissing",
  notConfigured: "agentDescNotConfigured",
  needsVerification: "agentDescVerify",
  quotaPending: "quotaTelemetryUnknown",
};

export function agentLabel(agent) {
  if (Object.hasOwn(displayNames, agent.id)) return displayNames[agent.id];
  const kind = Object.hasOwn(displayNames, agent.kind) ? agent.kind
    : accountKinds.find(name => agent.id?.startsWith(name + "-"));
  const provider = Object.hasOwn(displayNames, kind) ? displayNames[kind] : "";
  const label = agent.label || (kind && agent.id?.startsWith(kind + "-")
    ? agent.id.slice(kind.length + 1) : agent.id);
  return provider && label && !label.toLowerCase().startsWith(provider.toLowerCase() + " ")
    ? provider + " · " + label : label;
}

function currentQuota(quota) {
  return Number.isFinite(quota?.remaining_pct) && !["unknown", "stale"].includes(quota.status);
}

export function agentStatus(agent) {
  if (agent.configurable && !agent.install && agent.state === "missing") return ["notConfigured", "neutral"];
  if (agent.routable) return ["ready", "ok"];
  if (agent.reason === "settings_override") return ["conflict", "warn"];
  if (agent.state === "missing") return ["missing", "neutral"];
  if (agent.reason === "paid_session") return ["blocked", "danger"];
  if (agent.next_action === "verify") return ["needsVerification", "info"];
  if (agent.next_action === "signin" || agent.state === "sign_in" || agent.reason === "sign_in_required"
      || agent.quota?.status === "auth_required") return ["signInRequired", "warn"];
  if (agent.next_action === "confirm_billing" && agent.can_acknowledge_billing) {
    return ["confirmSubscription", "warn"];
  }
  if (agent.next_action === "allow_routing" || (agent.state === "blocked" && agent.admitted && !agent.reason)) {
    return ["notAllowed", "info"];
  }
  if (agent.reason === "quota_exhausted" || (agent.routable == null &&
      (agent.quota?.status === "exhausted" || (currentQuota(agent.quota) && agent.quota.remaining_pct === 0)))) {
    return ["exhausted", "danger"];
  }
  if (agent.reason === "quota_unknown") return ["quotaPending", "info"];
  if (agent.state === "blocked" || (agent.ready && agent.routable === false)) return ["blocked", "warn"];
  return (agent.routable ?? agent.ready) ? ["ready", "ok"] : ["needsVerification", "info"];
}

export function agentPill(agent, includeName = false) {
  if (agent.enabled === false) {
    return pill((includeName ? agentLabel(agent) + " · " : "") + t("agentPaused"), "neutral");
  }
  const [key, tone] = agentStatus(agent);
  const name = agentLabel(agent);
  if (includeName && currentQuota(agent.quota)) {
    if (key === "ready") {
      const readyTone = agent.quota.remaining_pct <= 15 ? "warn" : tone;
      return pill(`${name} ${percentLabel(agent.quota.remaining_pct)}`, readyTone);
    }
    if (key === "exhausted") {
      return pill(`${name} ${percentLabel(agent.quota.remaining_pct)}`, "danger");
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

function focusAgentCard(id) {
  const card = document.getElementById("agent-" + id);
  if (!card) return false;
  const details = card.closest("details");
  if (details) details.open = true;
  const action = card.querySelector("[data-agent-action]:not(:disabled):not([hidden])") || card;
  action.focus({preventScroll: true});
  card.scrollIntoView({block: "nearest"});
  return true;
}

function signIn(ctx, kind, profile, start = async () => profile, name = agentLabel({id: profile || kind})) {
  const path = "/api/agents/signin";
  const error = errorBox();
  const status = h("p", {role: "status"}, t("signInWaiting"));
  const connection = h("div", {class: "stack tight"});
  // Preserve long pastes so the server rejects them before consuming a one-shot code.
  const code = h("input", {required: true, autocomplete: "off", spellcheck: "false"});
  let submitted = false;
  const codeError = errorBox();
  const submit = copper(t("submitCode"), null, {type: "submit"});
  const form = h("form", {class: "stack tight", hidden: true, onsubmit: event => {
    event.preventDefault();
    void run(submit, codeError, async () => {
      const flow = await post(flowPath + "/code", {code: code.value.trim()});
      submitted = true;
      showFlow(flow);
      code.value = "";
      if (!pending) void ctx.refresh();
    });
  }}, field(t("deviceCode"), code), submit, codeError);
  const cancel = button(t("cancel"), () => void run(cancel, error, async () => {
    if (flowPath && pending) await remove(flowPath);
    pending = false;
    dialog.close();
  }));
  const steps = h("p", {class: "muted", hidden: true}, t("signInSteps"));
  const summary = h("span", {class: "row", hidden: true});
  const agentPage = h("a", {class: "button", hidden: true, onclick: () => {
    dialog.close();
    if (location.hash === agentPage.getAttribute("href")) focusAgentCard(routeParam("id"));
  }}, t("openAgents"));
  const dialog = showDialog(t("signInTitle", {name}), h("div", {class: "stack"},
    status, summary, steps, connection, form, error, cancel, agentPage));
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
    showError(error, null);
    const needsRouting = !pending && flow.signed_in === true && flow.admitted === false &&
      flow.code === "not_allowed";
    const fallback = pending ? "signInWaiting" : flow.admitted ? "verified" :
      flow.signed_in && flow.code === "billing_unverified" ? "signInNeedsConfirm" : "signInNotVerified";
    status.textContent = needsRouting ? t("signInAllowRouting") : flow.message || t(fallback);
    summary.hidden = pending;
    summary.replaceChildren(...(flow.signed_in
      ? [pill(t(flow.admitted ? "verified" : "diagnosticsSignedInBlocked"), flow.admitted ? "ok" : "warn")]
      : []));
    agentPage.hidden = pending || flow.admitted === true;
    agentPage.textContent = t(needsRouting ? "openRoutingProfile" : "openAgents");
    // The verdict and the device code are distinct. Older payloads used code for the device code.
    const candidate = flow.device_code || flow.code;
    const deviceCode = pending && /^[A-Z0-9]{4}-[A-Z0-9]{4,5}$/.test(candidate) ? candidate : "";
    const signature = JSON.stringify([flow.url, deviceCode, pending, submitted]);
    if (signature !== credentials) {
      credentials = signature;
      const link = pending && oauthLink(flow.url, kind);
      connection.replaceChildren(...[link, link && deviceCode &&
        h("p", null, t("signInDisplayCode"), " · ", h("code", null, deviceCode)),
        link && kind === "codex" && !deviceCode && h("p", {class: "muted"}, t("signInHostCode"))].filter(Boolean));
      steps.hidden = !link;
      steps.textContent = t(deviceCode || kind === "codex" ? "signInDeviceSteps" : "signInSteps");
      form.hidden = !link || Boolean(deviceCode) || submitted || kind === "codex";
    }
    cancel.hidden = !pending;
  }
  async function poll() {
    if (!dialog.open || !pending) return;
    let delay = 1600;
    try {
      showFlow(await get(flowPath));
      if (!pending) void ctx.refresh();
    } catch (problem) {
      if (problem.name !== "AbortError") showError(error, problem);
      if (problem.status === 404) pending = false;
      if (problem.retryAfter) delay = Math.max(delay, problem.retryAfter * 1000);
    }
    if (pending && dialog.open) timer = setTimeout(poll, delay);
  }
  void (async () => {
    try {
      const selected = await start();
      if (!dialog.open) return;
      const flow = await post(path, {provider: kind, ...(selected ? {profile: selected} : {})});
      agentPage.href = agentLink(selected || kind);
      if (flow.flow_id) flowPath = path + "/" + encodeURIComponent(flow.flow_id);
      if (!dialog.open) {
        if (flowPath && !ctx.sessionSignal.aborted) await remove(flowPath);
        return;
      }
      showFlow(flow);
      if (flowPath && pending) void poll();
      else void ctx.refresh();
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
  const minutes = Math.ceil((Date.parse(value) - Date.now()) / 60000);
  if (!Number.isFinite(minutes) || minutes <= 0) return "";
  const format = new Intl.NumberFormat(locale.lang, {style: "unit", unit: minutes < 60 ? "minute" : "hour"});
  return t("quotaReset", {time: format.format(minutes < 60 ? minutes : Math.ceil(minutes / 60))});
}

export function agentReason(reason, fallback = "") {
  const key = "agentReason_" + reason;
  return reason && hasTranslation(key) ? t(key) : fallback;
}

function opencodeModelControl(ctx, status, error) {
  const models = status.free_models;
  const select = h("select", null, h("option", {value: "default"}, t("opencodeAutoModel")),
    status.pin !== "default" && !status.pin_available
      && h("option", {value: status.pin, disabled: true}, status.pin),
    models.map(model => h("option", {value: model}, model)));
  select.value = status.pin;
  const save = button(t("opencodeSaveModel"), () => void run(save, error, async () => {
    await post("/api/agents/opencode/models", {model: select.value});
    await ctx.refresh();
  }), {disabled: true});
  const refresh = button(t("opencodeRefreshModels"), () => void run(refresh, error, async () => {
    await get("/api/agents/opencode/models");
    await ctx.refresh();
  }));
  select.addEventListener("change", () => { save.disabled = select.value === status.pin; });
  return h("div", null,
    h("div", {class: "row"}, h("label", null, t("opencodeFreeModel"), " ", select), save, refresh),
    !status.free_available && h("p", {class: "muted"}, t("opencodeNoFreeModels")),
    status.pin !== "default" && !status.pin_available
      && h("p", {class: "muted"}, t("opencodePinUnavailable")));
}

function activeAssignments(jobs) {
  const assignments = new Map();
  for (const job of jobs) {
    if (!["running", "canceling"].includes(job.status)) continue;
    // WorkService adds live child assignments without a phase. A phase provider
    // can be a requested pin recorded before dispatch, even after failover.
    const profiles = new Set((job.steps ?? [])
      .filter(step => !step.phase && ["running", "leased"].includes(step.status))
      .map(step => step.provider).filter(Boolean));
    for (const profile of profiles) {
      if (!assignments.has(profile)) assignments.set(profile, []);
      assignments.get(profile).push(job.title || job.id);
    }
  }
  return assignments;
}

function agentCard(ctx, agent, verificationMessages, assignments) {
  const [status, tone] = agentStatus(agent);
  const error = errorBox();
  const paused = agent.enabled === false;
  const remaining = agent.quota?.remaining_pct;
  const jobs = assignments.get(agent.id) ?? [];
  const quota = agent.quota ?? {};
  const hasQuota = Number.isFinite(remaining) && quota.status !== "unknown";
  const lastReading = hasQuota && (agent.kind === "claude" || agent.quota.status === "stale");
  const ringTone = paused || quota.status === "stale" ? "neutral"
    : status === "exhausted" || remaining === 0 ? "danger" : hasQuota && remaining <= 15 ? "warn" : tone;
  const toggle = button(t(paused ? "agentEnable" : "agentPause"), () => void run(toggle, error, async () => {
    await post(`/api/agents/${encodeURIComponent(agent.id)}/toggle`, {enabled: paused});
    await ctx.refresh();
  }));

  const verification = h("p", {class: "wrap", role: "status"});
  const setVerification = message => {
    if (message) verificationMessages.set(agent.id, message);
    else verificationMessages.delete(agent.id);
    verification.textContent = message;
    verification.hidden = !message;
  };
  setVerification(verificationMessages.get(agent.id) || "");
  async function check() {
    setVerification("");
    const scope = store.projectId ? {project_id: store.projectId} : {};
    const result = await post("/api/onboarding/verify", {providers: [agent.id], refresh_quota: true, ...scope});
    const item = result.providers.find(row => row.name === agent.id);
    setVerification(item?.message || agentReason(item?.reason, t("setupVerifyHint")));
    await ctx.refresh();
    setVerification(verificationMessages.get(agent.id) || "");
  }

  const verify = primary(t("verify"), () => void run(verify, error, () => check()), {disabled: !agent.checkable});
  const openSignIn = () => signIn(ctx, agent.kind, agent.id === agent.kind ? undefined : agent.id,
    undefined, agentLabel(agent));

  let action = verify;
  let extra = null;
  if (status === "missing" && agent.install) {
    action = installAction(ctx, agent);
  } else if (status === "notConfigured") {
    action = copper(t("configureAgent"), () => configureAdapter(ctx, agent));
  } else if ((status === "signInRequired" || agent.reason === "paid_session") && oauthHosts[agent.kind]) {
    action = copper(t("signInOneClick"), openSignIn);
  } else if (agent.reason === "settings_override" && accountKinds.includes(agent.kind)) {
    action = copper(t("cleanProfile"), () => createAccount(ctx, agent.kind));
  } else if (agent.reason === "routing_policy" || agent.reason === "account_excluded") {
    action = h("a", {class: "button", href: "#/settings?tab=routing"}, t("routing"));
  } else if (status === "notAllowed") {
    const allow = copper(t("allowRouting", {name: agentLabel(agent)}), () => void run(allow, error, async () => {
      const projectId = store.projectId;
      const [config, selection] = await Promise.all([
        get("/api/onboarding/status"),
        projectId ? get("/api/projects") : null,
      ]);
      if (ctx.signal.aborted) return;
      const project = selection?.projects.find(item => item.id === projectId);
      const defaults = {providers: [...new Set([...config.allowed_providers, agent.id])],
        routing_policy: config.routing_policy};
      const review = async request => {
        const {plan} = await post("/api/onboarding/plan", request);
        if (!ctx.signal.aborted) reviewRouting(ctx, plan);
      };
      if (!project?.routing_configurable || project.providers.includes(agent.id)) {
        await review(defaults);
        return;
      }
      const choiceError = errorBox();
      const options = [
        [t("allowProjectRouting", {project: project.name}), {project_id: project.id, add_provider: agent.id}],
        [t("allowDefaultRouting"), defaults],
      ];
      const dialog = showDialog(t("allowRouting", {name: agentLabel(agent)}), h("div", {class: "stack"},
        options.map(([label, request]) => {
          const choose = button(label, () => void run(choose, choiceError, async () => {
            await review(request);
            dialog.close();
          }));
          return choose;
        }), choiceError));
    }));
    action = allow;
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
  } else if (status === "ready" || agent.next_action === "refresh_quota" || status === "exhausted") {
    const refreshBtn = button([svgIcon("refresh", 15), t("refresh")],
      () => void run(refreshBtn, error, check), {disabled: !agent.checkable});
    action = refreshBtn;
  }

  const reset = agent.quota?.reset_at;
  const resetLabel = countdown(reset);
  const observed = dateLabel(quota.observed_at);
  const windowName = quota.window?.name ?? quota.window ?? quota.window_name;
  const pool = quota.quota_pool;
  const tr = locale.lang === "tr";
  const meta = h("div", {class: "agent-card-meta agent-quota-meta wrap"},
    pool && h("div", null, quota.shared_pool ? (tr ? "Ortak havuz" : "Shared pool") : (tr ? "Havuz" : "Pool"), " · ", pool),
    typeof windowName === "string" && windowName && h("div", null, tr ? "Dönem" : "Window", " · ", windowName),
    observed && h("div", null, t("observed"), " · ", h("time", {datetime: quota.observed_at}, observed)),
    resetLabel && h("time", {datetime: reset, "data-reset": reset, title: dateLabel(reset)}, resetLabel));
  const reverify = status === "signInRequired" && oauthHosts[agent.kind] && agent.checkable ? verify : null;
  const configure = agent.configurable && status !== "notConfigured" &&
    button(t("configureAgent"), () => configureAdapter(ctx, agent));
  const revoke = agent.billing_acknowledged && button(t("billingRevoke"), () =>
    confirmAgentAction(ctx, "billingRevoke", "billingRevokeHint", agent,
      () => post("/api/agents/billing-revoke", {profile: agent.id})));
  const deleteProfile = agent.removable && button(t("removeProfile"), () =>
    confirmAgentAction(ctx, "removeProfile", "removeProfileHint", agent,
      () => remove(`/api/agents/profiles/${encodeURIComponent(agent.id)}`, {confirmed: true})));

  const description = t(paused ? "agentDescPaused" : statusDescriptions[status] ?? "agentDescVerify");
  const blockers = (agent.blockers ?? []).map(item => item.text || agentReason(item.code)).filter(Boolean);
  const usable = agent.quota?.usable_pct;
  const threshold = agent.quota?.hard_threshold_pct;
  const quotaContext = Number.isFinite(usable)
    ? t(Number.isFinite(threshold) ? "quotaUsableThreshold" : "quotaUsablePct",
      {usable: percentLabel(usable), threshold: Number.isFinite(threshold) ? percentLabel(threshold) : ""})
    : Number.isFinite(threshold) && t("quotaThresholdOnly", {threshold: percentLabel(threshold)});
  if (!blockers.length && agent.reason) blockers.push(agentReason(agent.reason, description));
  const next = agent.next_action;
  action?.setAttribute("data-agent-action", "");
  return h("article", {id: "agent-" + agent.id, tabindex: "-1", class: paused ? "card agent-card paused" : "card agent-card"},
    h("div", {class: "agent-card-top"},
      h("div", {class: "agent-card-info"},
        h("h2", {class: "agent-card-title"}, agentLabel(agent)),
        agent.id !== agent.kind && h("small", {class: "muted wrap"}, agent.id),
        h("div", null, agentPill(agent)),
        jobs.length > 0 && h("div", {class: "agent-active-jobs wrap"},
          h("strong", null, t("activeJobs", {count: jobs.length})),
          jobs.map(title => h("div", null, title))),
        !hasQuota && h("p", {class: "agent-quota-unknown muted"}, t("quotaUnknown")),
        quota.status === "stale" && h("p", {class: "muted"}, t("quotaTelemetryStale")),
        meta),
      hasQuota && quotaRing(remaining, ringTone, t(lastReading ? "quotaLastReading" : "quota"))),
    h("details", {class: "agent-details"}, h("summary", null, t("details")),
      h("p", {class: "agent-card-desc"}, status === "notAllowed" || paused || !blockers.length ? description : blockers[0]),
      status === "missing" && agent.install &&
        h("p", {class: "muted"}, t("installOnHost", {name: agentLabel(agent)})),
      (blockers.length > 1 || ((status === "notAllowed" || paused) && blockers.length > 0))
        && h("ul", null, blockers.slice(status === "notAllowed" || paused ? 0 : 1).map(text => h("li", null, text))),
      quotaContext && agent.reason !== "quota_below_threshold" && h("p", {class: "muted"}, quotaContext),
      agent.quota?.telemetry_exception && h("p", {class: "muted"}, t("quotaTelemetryException")),
      agent.routable && !agent.quota?.telemetry_exception && (quota.status ?? "unknown") === "unknown"
        && h("p", {class: "muted"}, t("quotaTelemetryUnknown")),
      agent.chat_only_note && h("p", {class: "muted"}, agent.chat_only_note),
      agent.routable && agent.explicit_only && h("p", {class: "muted"}, t("selectAgentExplicitly")),
      !paused && next && next !== "none" && h("p", {class: "muted"}, t("nextStep"), " · ",
        nextActionLabel(next, agent.kind)),
      locale.mode === "expert" && agent.reason && h("small", {class: "muted wrap"}, agent.reason)),
    extra,
    agent.opencode_models?.macos && h("p", {class: "muted"}, t("opencodeMacIsolation")),
    agent.opencode_models && (status !== "missing" || agent.opencode_models.pin !== "default")
      && opencodeModelControl(ctx, agent.opencode_models, error),
    verification, error,
    h("div", {class: "agent-card-footer"}, h("div", {class: "row"},
      action, reverify, configure, paused && toggle,
      (!paused || revoke || deleteProfile) && (locale.mode === "expert"
        ? h("div", {class: "row"}, !paused && toggle, revoke, deleteProfile)
        : h("details", null, h("summary", null, t("advanced")),
          h("div", {class: "row"}, !paused && toggle, revoke, deleteProfile))))));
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
  return h("a", {class: "button copper", href: agent.install.url, target: "_blank", rel: "noopener noreferrer"},
    svgIcon("external", 15), t("openInstallPage"));
}

function nextActionLabel(action, kind) {
  return t(action === "signin" && !oauthHosts[kind] ? "signInOnHost" : "nextAction_" + action);
}

export function supportsAutomaticChat(agent) {
  return agent.kind !== "agy" && !agent.explicit_only && !agent.chat_only_note;
}

// The official publisher package is installed only after the person confirms the exact command.
export function installCli(ctx, agent) {
  const plan = agent.install;
  const manager = installManagers.get(plan.method) ?? plan.method;
  const path = `/api/agents/${encodeURIComponent(agent.kind)}/install`;
  const error = errorBox();
  const status = h("p", {role: "status"});
  const retryStatus = button(t("retry"), () => void poll(), {hidden: true});
  const recheck = button(t("recheckDetection"), () => void run(recheck, error, async () => {
    const {detected} = await post(path, {recheck: true});
    if (!dialog.open) return;
    if (detected) await confirmDetection();
    else showError(error, new Error(t("installNotStartable", {name: agentLabel(agent)})));
  }), {hidden: true});
  const verify = button(t("verify"), () => void run(verify, error, async () => {
    const {providers} = await post("/api/onboarding/verify", {providers: [agent.id], refresh_quota: true});
    const outcome = providers.find(item => item.name === agent.id);
    status.textContent = outcome?.message || t("setupVerifyHint");
    await ctx.refresh();
  }), {hidden: true});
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
    h("div", {class: "stack"}, consent, status, verify, error, retryStatus, recheck));
  let timer;
  dialog.addEventListener("close", () => clearTimeout(timer));
  function show(job) {
    const detectionFailed = job.state === "failed" && job.exit_code === 0;
    consent.hidden = ["running", "succeeded"].includes(job.state) || detectionFailed;
    recheck.hidden = job.state !== "failed";
    showError(error, null);
    status.textContent = ["idle", "succeeded"].includes(job.state) ? "" : t("install_" + job.state);
    if (detectionFailed) {
      showError(error, new Error(t("installNotStartable", {name: agentLabel(agent)})));
    }
    return job.state;
  }
  async function confirmDetection() {
    const {agents} = await get("/api/agents/status");
    if (!dialog.open) return;
    const detected = agent.kind === "ollama" || agents.some(item => item.id === agent.id && item.state !== "missing");
    recheck.hidden = detected;
    if (!detected) {
      showError(error, new Error(t("installNotStartable", {name: agentLabel(agent)})));
      return;
    }
    consent.hidden = true;
    status.textContent = t("install_succeeded");
    verify.hidden = !agents.some(item => item.id === agent.id && item.checkable);
    await ctx.refresh();
  }
  async function poll() {
    if (!dialog.open) return;
    retryStatus.hidden = true;
    try {
      const state = show(await get(path));
      if (state === "running") {
        timer = setTimeout(poll, 2000);
      } else if (state === "succeeded") {
        await confirmDetection();
      }
    } catch (problem) {
      if (problem.name === "AbortError" || !dialog.open) return;
      showError(error, problem);
      if (problem.retryAfter) timer = setTimeout(poll, problem.retryAfter * 1000);
      else retryStatus.hidden = false;
    }
  }
  if (!plan.state || ["running", "succeeded"].includes(show(plan))) void poll();
}

// Each account gets its own clean profile, then the same verified sign-in flow as the cards.
function createAccount(ctx, kind, options = {}) {
  const name = options.name || options.label
    ? agentLabel({id: options.name, kind, label: options.label}) : agentLabel({id: kind});
  signIn(ctx, kind, undefined, async () =>
    (await post("/api/agents/profiles/create-clean", {provider: kind, ...options})).name, name);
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

function diagnostics(ctx) {
  const status = h("p", {role: "status"}, t("loading"));
  const error = errorBox();
  const content = h("div", {class: "stack"});
  const dialog = showDialog(t("diagnostics"), h("div", {class: "stack"}, status, content, error));
  const group = (key, rows) => h("section", {class: "stack tight"}, h("h3", null, t(key)),
    h("ul", null, rows.map(row => h("li", {class: "wrap"}, row))));
  const query = store.projectId ? "?" + new URLSearchParams({project_id: store.projectId}) : "";
  void get("/api/system/doctor" + query).then(({host, tools, store, providers, provider_guidance}) => {
    if (!dialog.open) return;
    status.hidden = true;
    const guidance = new Map((provider_guidance ?? []).map(item => [item.name, item]));
    const summary = [];
    const rows = providers.map(item => {
      const check = guidance.get(item.name);
      const agent = ctx.agents?.()?.find(agent => agent.id === item.name);
      const code = check?.reason ?? item.reason ?? agent?.reason;
      const next = check?.next_action ?? agent?.next_action;
      const blocked = Boolean(code || (next && next !== "none"));
      const reason = check?.message || agent?.blockers?.[0]?.text ||
        agentReason(code, t(blocked ? "agentDescBlocked" : "diagnosticsUnchecked"));
      const stage = item.installed === false ? "install" : item.authenticated === false ? "signin" : "admission";
      const name = agentLabel(agent ?? {id: item.name});
      summary.push([name, t("diagnosticsStage_" + stage), reason].join(" · "));
      const auth = item.authenticated === true ? (blocked ? "diagnosticsSignedInBlocked" : "diagnosticsSignedIn")
        : item.authenticated === false ? "signInRequired" : "diagnosticsUnchecked";
      return h("div", {class: "stack tight"},
        h("a", {href: agentLink(item.name), onclick: () => dialog.close()}, name), t(auth),
        h("p", null, reason),
        next && next !== "none" && h("p", {class: "muted"}, t("nextStep"), " · ", nextActionLabel(next, agent?.kind)));
    });
    const report = h("textarea", {readonly: true, value: summary.join("\n"), rows: 5});
    const copy = button(t("diagnosticsCopy"), () => {
      report.select();
      if (navigator.clipboard) void navigator.clipboard.writeText(report.value)
        .then(() => ctx.toast(t("diagnosticsCopied"))).catch(() => {});
    });
    content.append(
      group("diagnosticsHost", [`${host.os} · ${host.arch}`, `Python ${host.python_version}`]),
      group("diagnosticsStore", [t(store.read_only ? "diagnosticsReadOnly" : "diagnosticsWritable"),
        t("diagnosticsWorkspaces", {count: store.workspaces})]),
      group("diagnosticsTools", Object.entries(tools).map(([name, item]) =>
        [displayNames[name] ?? name, " · ", item.path || t(item.status === "ide_only" ? "diagnosticsIdeOnly" : "missing"),
          item.status === "launcher_only" && " · " + t("diagnosticsLauncherOnly")])),
      group("diagnosticsAuth", rows),
      h("details", null, h("summary", null, t("diagnosticsSummary")),
        field(t("diagnosticsSummary"), report), copy));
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

function ollamaCard(ctx, plan, installed) {
  const error = errorBox();
  const list = h("ul", {hidden: true});
  const agent = {id: "ollama", kind: "ollama", install: plan};
  const install = plan && installAction(ctx, agent);
  install?.setAttribute("data-agent-action", "");
  if (install) install.hidden = installed === true && plan.state !== "running";
  async function findModels() {
    const {models} = await get("/api/setup/ollama/models");
    if (install) install.hidden = true;
    list.replaceChildren(...(models.length ? models.map(model => h("li", null, model.name,
      model.providers?.length ? " · " + model.providers.join(", ") : "")) : [h("li", null, t("noModels"))]));
    list.hidden = false;
  }
  const discover = button([svgIcon("refresh", 15), t("discover")],
    () => void run(discover, error, findModels), {"data-agent-action": ""});
  return h("article", {id: "agent-ollama", tabindex: "-1", class: "card agent-card"},
    h("div", {class: "agent-card-top"},
      h("div", {class: "agent-card-info"},
        h("h2", {class: "agent-card-title"}, t("ollama")))),
    list, error,
    h("div", {class: "agent-card-footer"},
      h("div", {class: "row"}, discover, button(t("configureAgent"), () => configureAdapter(ctx, agent)), install)));
}

export function mountAgents(ctx) {
  const connection = connectionBanner(() => ctx.refresh());
  const cards = h("div", {class: "agent-grid"}, empty(t("loading")));
  const verificationMessages = new Map();
  const optionalCards = h("div", {class: "agent-grid"});
  const optional = h("details", {class: "stack", hidden: true},
    h("summary", null, t("optionalProviders")), optionalCards);
  const startHeading = h("h2", {hidden: true}, t("startWithAgents"));
  const clock = h("p", {class: "muted", hidden: true}, t("clockSkew"));
  const quotaConflict = h("p", {class: "muted", hidden: true});
  const quickChat = h("div", {class: "quick-chat-bar", hidden: true},
    h("div", {class: "quick-chat-copy"}, svgIcon("spark", 18), h("span", null, t("quickChatPrompt"))),
    h("a", {class: "button copper", href: "#/chat"}, t("goToChat"), svgIcon("arrowRight", 16)));
  ctx.stage.append(h("section", {class: "view"},
    h("header", {class: "view-header"},
      h("div", null, h("h1", null, t("agents")), h("p", {class: "view-subtitle"}, t("agentsSubtitle"))),
      h("div", {class: "row"}, h("a", {class: "button", href: "#/settings?tab=routing"}, t("routing")),
        ctx.reopenSetup && button(t("setup"), () => void ctx.reopenSetup().catch(problem => ctx.toast(problem.message))),
        button(t("diagnostics"), () => diagnostics(ctx)),
        primary(t("addAccount"), () => addAccountDialog(ctx)))),
    connection.element, clock, quotaConflict, startHeading, cards, optional, quickChat));
  let signature;
  let focusedAgent;
  function locationChanged() {
    const id = routeParam("id");
    if (!id) {
      focusedAgent = null;
      return false;
    }
    if (focusedAgent === id) return true;
    if (!focusAgentCard(id)) return false;
    focusedAgent = id;
    return true;
  }
  return {
    locationChanged,
    update({agents, agentError, jobs = [], workError, clockSkew, codexQuotaConflict, codexQuotaSeatScopeUnverified,
      telegramConfigured, ollamaInstall, ollamaInstalled}) {
      connection.update(agentError);
      if (!agents) {
        cards.hidden = Boolean(agentError);
        return;
      }
      const assignments = activeAssignments(workError ? [] : jobs);
      const next = JSON.stringify([agents, [...assignments], telegramConfigured, ollamaInstall,
        ollamaInstalled, [...verificationMessages]]);
      if (signature !== next) {
        signature = next;
        const focused = document.activeElement?.closest(".agent-card");
        if (focused?.id === "agent-" + focusedAgent) focusedAgent = null;
        const providers = agents.filter(agent => agent.id !== "ollama");
        const installed = providers.filter(agent => agent.state !== "missing");
        const primaryAgents = installed.length ? installed
          : starterAgents.map(id => providers.find(agent => agent.id === id)).filter(Boolean);
        const primaryCards = primaryAgents.map(agent => agentCard(ctx, agent, verificationMessages, assignments));
        if (telegramConfigured === false) primaryCards.push(telegramShortcutCard());
        cards.replaceChildren(...primaryCards);
        cards.hidden = primaryCards.length === 0;
        startHeading.hidden = installed.length > 0 || primaryAgents.length === 0;
        optionalCards.replaceChildren(
          ...providers.filter(agent => !primaryAgents.includes(agent)).map(agent => agentCard(ctx, agent, verificationMessages, assignments)),
          ollamaCard(ctx, ollamaInstall, ollamaInstalled));
        optional.hidden = false;
      }
      quickChat.hidden = Boolean(agentError) || !agents.some(agent =>
        agent.routable && agent.enabled !== false && supportsAutomaticChat(agent));
      locationChanged();
      clock.hidden = !clockSkew;
      quotaConflict.hidden = !codexQuotaSeatScopeUnverified && !codexQuotaConflict;
      quotaConflict.textContent = codexQuotaSeatScopeUnverified ? t("codexQuotaSeatScopeUnverified")
        : codexQuotaConflict ? t("codexQuotaConflict") : "";
      for (const grid of [cards, optionalCards]) {
        for (const timer of grid.querySelectorAll("[data-reset]")) timer.textContent = countdown(timer.dataset.reset);
      }
    },
  };
}
