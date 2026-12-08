import {get, post, remove} from "../api.js";
import {showDemo} from "../components/setup-modal.js";
import {button, copper, errorBox, field, h, pill, primary, run, showError} from "../dom.js";
import {dateLabel, locale, t} from "../i18n.js";
import {svgIcon} from "../icons.js";
import {qr} from "../qr.js";
import {reviewRouting} from "./projects.js";

function general(ctx) {
  const error = errorBox();
  const lang = h("select", {value: locale.lang}, h("option", {value: "en", lang: "en"}, "English"),
    h("option", {value: "tr", lang: "tr"}, "Türkçe"));
  const mode = h("select", {value: locale.mode},
    h("option", {value: "simple"}, t("simple")), h("option", {value: "expert"}, t("expert")));
  const save = primary(t("save"), null, {type: "submit"});
  const lock = button(t("lock"), () => void run(lock, error, ctx.lock));
  return h("form", {class: "card settings-form", onsubmit: event => {
    event.preventDefault();
    void run(save, error, () => ctx.preferences({lang: lang.value, mode: mode.value}));
  }}, field(t("language"), lang), field(t("mode"), mode),
  h("div", {class: "row"}, save, lock, button(t("tryDemo"), showDemo)), error);
}

function telegram(ctx) {
  const error = errorBox();
  const statusCard = h("section", {class: "card stack"});
  const pairCard = h("section", {class: "card stack"});
  const pairBody = h("div", {class: "stack"});
  const token = h("input", {type: "password", autocomplete: "off", spellcheck: "false", required: true});
  const botBadge = h("div", {class: "row"});
  let activePairingId = null;
  let pollTimer = null;
  let botReady = false;

  function stopPoll() {
    if (pollTimer) {
      clearTimeout(pollTimer);
      pollTimer = null;
    }
  }
  ctx.signal.addEventListener("abort", stopPoll, {once: true});

  async function refreshStatus() {
    const data = await get("/api/telegram/status");
    if (ctx.signal.aborted) return;
    botReady = Boolean(data.configured);
    const svc = data.service || {};
    const svcTone = svc.active ? "ok" : "neutral";
    const membersList = (data.members || []).length
      ? h("div", {class: "stack tight"},
        h("strong", null, t("telegramMembers")),
        ...data.members.map(member => {
          const removeBtn = button(t("telegramRemove"), () => void run(removeBtn, error, async () => {
            await remove("/api/telegram/members/" + encodeURIComponent(member.slot));
            await refreshStatus();
            void ctx.refresh();
          }));
          return h("div", {class: "row between"}, h("span", null, member.label || member.slot), removeBtn);
        }))
      : h("p", {class: "muted"}, t("telegramNotConnected"));

    const sendTest = button(t("telegramSendTest"), () => void run(sendTest, error, async () => {
      await post("/api/telegram/test", {});
      ctx.toast(t("telegramTestSent"));
    }), {disabled: !data.configured});

    const svcAction = (label, action) => {
      const btn = button(label, () => void run(btn, error, async () => {
        await post("/api/telegram/service", {action});
        await refreshStatus();
      }));
      return btn;
    };

    const svcControls = h("div", {class: "row"},
      pill(`${t("telegramService")}: ${svc.state || t("unknown")}`, svcTone),
      !svc.active && svcAction(t("telegramStartBot"), "start"),
      svc.active && svc.state !== "external" && svcAction(t("telegramStopBot"), "stop"),
      svc.active && svc.state !== "external" && svcAction(t("telegramRestartBot"), "restart"));

    statusCard.replaceChildren(
      h("div", {class: "row between"},
        h("h2", null, "Telegram"),
        pill(t(data.configured ? "telegramConnected" : "telegramNotConnected"), data.configured ? "ok" : "neutral")),
      membersList,
      h("div", {class: "row"}, sendTest),
      svcControls);
    startPairBtn.disabled = !botReady;
  }

  function renderPairing(pairing) {
    if (!pairing) {
      pairBody.replaceChildren();
      return;
    }
    if (pairing.state === "candidate" && pairing.candidate) {
      stopPoll();
      const who = [pairing.candidate.display_name, pairing.candidate.username && ("@" + pairing.candidate.username)]
        .filter(Boolean).join(" ");
      const ack = h("input", {type: "checkbox", onchange: () => { approve.disabled = !ack.checked; }});
      const approve = copper(t("telegramApproveBtn"), () => void run(approve, error, async () => {
        await post(`/api/telegram/pairings/${encodeURIComponent(pairing.id)}/confirm`, {approve: true, acknowledged: true});
        activePairingId = null;
        pairBody.replaceChildren(pill(t("configured"), "ok"));
        await refreshStatus();
        void ctx.refresh();
      }), {disabled: true});
      const reject = button(t("telegramRejectBtn"), () => void run(reject, error, async () => {
        await post(`/api/telegram/pairings/${encodeURIComponent(pairing.id)}/confirm`, {approve: false, acknowledged: false});
        activePairingId = null;
        pairBody.replaceChildren();
      }));
      pairBody.replaceChildren(
        h("h3", null, t("telegramApprove")),
        h("p", null, t("telegramCandidate", {name: who || "Telegram"})),
        h("label", {class: "row muted"}, ack, t("telegramNotice")),
        h("div", {class: "row"}, approve, reject));
      return;
    }
    if (pairing.state === "waiting") {
      if (!pairing.deep_link && !pairing.code) return;
      const link = pairing.deep_link || "";
      const cancel = button(t("cancel"), () => void run(cancel, error, async () => {
        stopPoll();
        await remove(`/api/telegram/pairings/${encodeURIComponent(pairing.id)}`);
        activePairingId = null;
        pairBody.replaceChildren();
      }));
      pairBody.replaceChildren(
        h("p", {class: "muted"}, t("telegramPairHint")),
        link && qr(link, t("telegramOpenLink")),
        h("code", {class: "pair-code"}, pairing.code || ""),
        h("div", {class: "row"},
          link && h("a", {href: link, class: "button copper", target: "_blank", rel: "noopener noreferrer"},
            svgIcon("external", 15), t("telegramOpenLink")),
          cancel),
        h("p", {class: "muted", role: "status"}, t("telegramWaiting")));
      return;
    }
    stopPoll();
    activePairingId = null;
    pairBody.replaceChildren(pill(t(pairing.state) || pairing.state, pairing.state === "configured" ? "ok" : "warn"));
  }

  function schedulePoll(id) {
    stopPoll();
    pollTimer = setTimeout(async () => {
      if (ctx.signal.aborted || activePairingId !== id) return;
      try {
        const next = await get(`/api/telegram/pairings/${encodeURIComponent(id)}`);
        if (ctx.signal.aborted || activePairingId !== id) return;
        renderPairing(next);
        if (next.state === "waiting") schedulePoll(id);
      } catch (problem) {
        if (problem.name !== "AbortError") showError(error, problem);
      }
    }, 2000);
  }

  const verifyBot = primary(t("verify"), null, {type: "submit"});
  const connectCard = h("form", {class: "card stack", onsubmit: event => {
    event.preventDefault();
    void run(verifyBot, error, async () => {
      const info = await post("/api/telegram/token", {token: token.value.trim()});
      token.value = "";
      botReady = true;
      startPairBtn.disabled = false;
      const handle = info.bot_username ? "@" + info.bot_username : t("connected");
      botBadge.replaceChildren(pill(`${handle} ✓`, "ok"));
      const pairing = await post("/api/telegram/pairings", {});
      activePairingId = pairing.id;
      renderPairing(pairing);
      if (pairing.state === "waiting") schedulePoll(pairing.id);
    });
  }},
  h("h2", null, t("telegramConnect")),
  h("p", {class: "muted"}, t("telegramGuide")),
  field(t("botToken"), token),
  h("div", {class: "row"}, verifyBot, botBadge));

  const startPairBtn = copper([svgIcon("qr", 16), t("telegramStartPair")], () => void run(startPairBtn, error, async () => {
    const pairing = await post("/api/telegram/pairings", {});
    activePairingId = pairing.id;
    renderPairing(pairing);
    if (pairing.state === "waiting") schedulePoll(pairing.id);
  }), {disabled: true});

  pairCard.append(
    h("h2", null, t("telegramPairStep")),
    h("p", {class: "muted"}, t("telegramPairHint")),
    h("div", {class: "row"}, startPairBtn),
    pairBody);

  void refreshStatus().catch(problem => {
    if (problem.name !== "AbortError") showError(error, problem);
  });
  return h("div", {class: "stack"},
    h("div", {class: "settings-grid"}, statusCard, h("div", {class: "stack"}, connectCard, pairCard)),
    error);
}

const runtimePath = "/api/settings/runtime";

function runtimeForm(ctx, title, values, ...fields) {
  const error = errorBox();
  const save = primary(t("save"), null, {type: "submit"});
  return h("form", {class: "card stack", onsubmit: event => {
    event.preventDefault();
    void run(save, error, async () => {
      await post(runtimePath, values());
      ctx.toast(t("saved"));
      await ctx.refresh();
    });
  }}, h("h2", null, t(title)), fields, error, h("div", {class: "row"}, save));
}

function runtimeToggle(name, checked, description) {
  const input = h("input", {type: "checkbox", name, checked, "aria-describedby": name + "-hint"});
  return [input, h("div", {class: "runtime-toggle"},
    h("label", null, input, t(name)),
    h("p", {id: name + "-hint", class: "muted"}, t(description)))];
}

function automationSettings(ctx, runtime) {
  const [failover, failoverField] = runtimeToggle("auto_failover", runtime.auto_failover, "runtimeFailoverHint");
  const [resume, resumeField] = runtimeToggle("auto_resume_default", runtime.auto_resume_default, "runtimeResumeHint");
  const [accounts, accountsField] = runtimeToggle("cross_account_failover",
    runtime.cross_account_failover && runtime.route_named_accounts, "runtimeAccountsHint");
  accounts.indeterminate = Boolean(runtime.cross_account_failover) !== Boolean(runtime.route_named_accounts);
  const threshold = h("input", {type: "number", name: "hard_quota_threshold_pct", min: 0, max: 100,
    step: "any", value: runtime.hard_quota_threshold_pct ?? "", "aria-describedby": "runtime-threshold-hint"});
  return runtimeForm(ctx, "runtimeAutomation", () => ({
    auto_failover: failover.checked,
    auto_resume_default: resume.checked,
    ...(!accounts.indeterminate && {
      cross_account_failover: accounts.checked,
      route_named_accounts: accounts.checked,
    }),
    hard_quota_threshold_pct: threshold.value === "" ? null : threshold.valueAsNumber,
  }), h("div", {class: "stack tight"}, failoverField, resumeField, accountsField),
  h("div", {class: "stack tight"}, field(t("hard_quota_threshold_pct"), threshold),
    h("p", {id: "runtime-threshold-hint", class: "muted"}, t("runtimeThresholdHint"))));
}

function advancedSettings(ctx, runtime) {
  const limits = [
    ["default_timeout_seconds", 60, 3600, 1],
    ["max_parallel_workers", 1, 8, 1],
    ["max_parallel_workers_per_pool", 1, 4, 1],
    ["max_retries", 0, 5, 1],
    ["proactive_warn_pct", 0, 100, "any"],
    ["proactive_handover_pct", 0, 100, "any"],
  ].map(([name, min, max, step]) => [name, h("input", {
    type: "number", name, min, max, step, required: true, value: runtime[name],
  })]);
  const model = h("input", {type: "text", name: "agy_model", value: runtime.agy_model || "default"});
  const reserves = ["claude", "codex", "agy"].map(provider => [provider, h("input", {
    type: "number", name: provider, min: 0, max: 95, step: "any", required: true,
    value: runtime.quota_reserves?.[provider] ?? 0,
  })]);
  return runtimeForm(ctx, "runtimeAdvanced", () => ({
    ...Object.fromEntries(limits.map(([name, input]) => [name, input.valueAsNumber])),
    agy_model: model.value.trim() || "default",
    quota_reserves: {
      ...runtime.quota_reserves,
      ...Object.fromEntries(reserves.map(([provider, input]) => [provider, input.valueAsNumber])),
    },
  }), h("div", {class: "runtime-fields"}, limits.map(([name, input]) => field(t(name), input))),
  field(t("agy_model"), model),
  h("fieldset", {class: "runtime-reserves"}, h("legend", null, t("runtimeReserves")),
    h("div", {class: "runtime-fields"}, reserves.map(([provider, input]) => field(t("runtimeReserve_" + provider), input)))));
}

function routing(ctx) {
  const runtimeCards = h("div", {class: "settings-grid"}, h("p", {class: "card muted", role: "status"}, t("loading")));
  void get(runtimePath).then(runtime => {
    if (ctx.signal.aborted) return;
    runtimeCards.replaceChildren(automationSettings(ctx, runtime));
    if (locale.mode === "expert") runtimeCards.append(advancedSettings(ctx, runtime));
  }).catch(problem => {
    if (!ctx.signal.aborted && problem.name !== "AbortError") {
      const error = errorBox();
      showError(error, problem);
      runtimeCards.replaceChildren(error);
    }
  });

  const content = h("div", {class: "card settings-form"}, t("loading"));
  const error = errorBox();
  void get("/api/onboarding/status").then(data => {
    if (!content.isConnected) return;
    const policy = h("select", {value: data.routing_policy},
      data.routing_policies.map(value => h("option", {value}, value)));
    const providers = data.providers.map(provider => {
      const input = h("input", {type: "checkbox", value: provider.name, checked: data.allowed_providers.includes(provider.name)});
      return [input, h("label", {class: "row"}, input, provider.name)];
    });
    const verify = button(t("verify"), () => void run(verify, error, async () => {
      const selected = providers.filter(([input]) => input.checked).map(([input]) => input.value);
      const result = await post("/api/onboarding/verify", {providers: selected});
      ctx.toast(t(result.providers.every(item => item.admitted) ? "verified" : "blockedPlan"));
    }));
    const review = primary(t("reviewPlan"), () => void run(review, error, async () => {
      const selected = providers.filter(([input]) => input.checked).map(([input]) => input.value);
      const {plan} = await post("/api/onboarding/plan", {providers: selected, routing_policy: policy.value});
      if (content.isConnected) reviewRouting(ctx, plan);
    }));
    content.replaceChildren(
      h("div", {class: "row between"}, h("h2", null, t("projects")),
        h("a", {class: "button", href: "#/projects"}, t("openProjects"))),
      data.workspaces.length > 0 && h("ul", null, data.workspaces.map(space => h("li", null, space.name, " · ", t(space.workspace_type))))
        || h("p", {class: "muted"}, t("noProjects")),
      field(t("policy"), policy),
      h("fieldset", {class: "card"}, h("legend", null, t("providers")), providers.map(([, label]) => label)),
      h("div", {class: "row"}, verify, review), error);
  }).catch(problem => {
    if (problem.name !== "AbortError") content.replaceChildren(h("p", {class: "error"}, problem.message));
  });
  return h("div", {class: "stack"}, runtimeCards, content);
}

function devices(ctx) {
  const info = h("div", {class: "stack tight", role: "status"});
  const error = errorBox();
  let expiry;
  const mint = primary(t("newPairCode"), () => void run(mint, error, async () => {
    const {code, expires_at: expiresAt} = await post("/api/access/pair-code");
    const address = new URL("/app", window.location.origin);
    address.hash = "/chat?pair=" + encodeURIComponent(code);
    info.replaceChildren(h("code", {class: "pair-code"}, code),
      h("p", {class: "muted"}, t("expires", {date: dateLabel(expiresAt)})));
    const image = qr(address.href, t("pairQR"));
    if (image) info.append(image);
    clearTimeout(expiry);
    expiry = setTimeout(() => info.replaceChildren(pill(t("expired"), "warn")), Math.max(0, Date.parse(expiresAt) - Date.now()));
  }));
  ctx.signal.addEventListener("abort", () => clearTimeout(expiry), {once: true});
  const update = h("div", {class: "stack tight", role: "status"});
  const statusError = errorBox();
  const renderUpdate = result => {
    update.replaceChildren(
      h("p", null, t("installed"), " · ", result.current_version),
      h("p", null, t("available"), " · ", result.latest_version || t("unknown")));
  };
  const refresh = button(t("refresh"), () => void run(refresh, statusError, async () =>
    renderUpdate(await get("/api/update?refresh=1"))));
  void get("/api/update").then(renderUpdate).catch(problem => {
    if (problem.name !== "AbortError") showError(statusError, problem);
  });
  return h("div", {class: "settings-grid"},
    h("section", {class: "card"}, h("h2", null, t("pairCode")), info, error, h("div", {class: "row"}, mint)),
    h("section", {class: "card"}, h("h2", null, t("update")), update, statusError, h("div", {class: "row"}, refresh)));
}

export function mountSettings(ctx) {
  const tabs = {general, telegram, routing, devices};
  const tabNames = Object.keys(tabs);
  const content = h("div", null);
  let active;
  let tabScope;
  ctx.signal.addEventListener("abort", () => tabScope?.abort(), {once: true});
  const navigation = h("div", {class: "row tab-actions"}, tabNames.map(name =>
    button(t(name), () => { location.hash = "#/settings?tab=" + name; }, {"aria-pressed": "false"})));
  function activateFromLocation() {
    const query = location.hash.split("?")[1] || "";
    const requested = new URLSearchParams(query).get("tab");
    const index = Math.max(0, tabNames.indexOf(requested));
    const name = tabNames[index];
    if (active === name) return;
    active = name;
    tabScope?.abort();
    tabScope = new AbortController();
    for (const item of navigation.children) item.setAttribute("aria-pressed", String(item === navigation.children[index]));
    content.replaceChildren(tabs[name]({...ctx, signal: tabScope.signal}));
  }
  ctx.stage.append(h("section", {class: "view"}, h("h1", null, t("settings")), navigation, content));
  window.addEventListener("hashchange", activateFromLocation, {signal: ctx.signal});
  activateFromLocation();
  return {};
}
