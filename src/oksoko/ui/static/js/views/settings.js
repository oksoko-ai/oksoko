import {get, post, remove} from "../api.js";
import {showDemo} from "../components/setup-modal.js";
import {button, copper, errorBox, field, h, pill, primary, run, showDialog, showError} from "../dom.js";
import {dateLabel, hasTranslation, locale, t} from "../i18n.js";
import {svgIcon} from "../icons.js";
import {qr} from "../qr.js";
import {store} from "../store.js";
import {reviewRouting} from "./projects.js";
import {agentLabel} from "./agents.js";

function general(ctx) {
  const error = errorBox();
  const lang = h("select", {value: locale.lang}, h("option", {value: "en", lang: "en"}, "English"),
    h("option", {value: "tr", lang: "tr"}, "Türkçe"));
  const mode = h("select", {value: locale.mode},
    h("option", {value: "simple"}, t("simple")), h("option", {value: "expert"}, t("expert")));
  const save = primary(t("save"), null, {type: "submit"});
  const lock = button(t("lock"), () => void run(lock, error, ctx.lock));
  const setup = ctx.reopenSetup && button(t("setup"), () => void run(setup, error, ctx.reopenSetup));
  return h("form", {class: "card settings-form", onsubmit: event => {
    event.preventDefault();
    void run(save, error, () => ctx.preferences({lang: lang.value, mode: mode.value}));
  }}, field(t("language"), lang), field(t("mode"), mode),
  h("div", {class: "row"}, save, lock, ctx.themeToggle?.(), setup, button(t("tryDemo"), () => showDemo())), error);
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
          return h("div", {class: "row between"}, h("span", null, member.label || (locale.mode === "expert" ? member.slot : t("telegramMember"))), removeBtn);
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
      pill(`${t("telegramService")}: ${t("telegramState_" + svc.state)}`, svcTone),
      !svc.active && svcAction(t("telegramStartBot"), "start"),
      svc.active && svc.state !== "external" && svcAction(t("telegramStopBot"), "stop"),
      svc.active && svc.state !== "external" && svcAction(t("telegramRestartBot"), "restart"));

    statusCard.replaceChildren(...[
      h("div", {class: "row between"},
        h("h2", null, "Telegram"),
        pill(t(data.configured ? "telegramConnected" : "telegramNotConnected"), data.configured ? "ok" : "neutral")),
      membersList,
      h("div", {class: "row"}, sendTest),
      svcControls,
      svc.detail && h("p", {class: "muted"}, svc.detail)].filter(Boolean));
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
  const [accounts, accountsField] = runtimeToggle("accountsTogether",
    runtime.cross_account_failover && runtime.route_named_accounts, "runtimeAccountsHint");
  accounts.indeterminate = Boolean(runtime.cross_account_failover) !== Boolean(runtime.route_named_accounts);
  const threshold = h("input", {type: "number", name: "hard_quota_threshold_pct", min: 0, max: 100,
    step: "any", value: runtime.hard_quota_threshold_pct ?? "", "aria-describedby": "runtime-threshold-hint"});
  return runtimeForm(ctx, "runtimeAutomation", () => ({
    auto_failover: failover.checked,
    auto_resume_default: resume.checked,
    ...(locale.mode !== "expert" && !accounts.indeterminate && {
      cross_account_failover: accounts.checked,
      route_named_accounts: accounts.checked,
    }),
    hard_quota_threshold_pct: threshold.value === "" ? null : threshold.valueAsNumber,
  }), h("div", {class: "stack tight"}, failoverField, resumeField, locale.mode !== "expert" && accountsField),
  h("div", {class: "stack tight"}, field(t("hard_quota_threshold_pct"), threshold),
    h("p", {id: "runtime-threshold-hint", class: "muted"}, t("runtimeThresholdHint"))));
}

function advancedSettings(ctx, runtime) {
  const limits = [
    ["default_timeout_seconds", 60, 3600, 1],
    ["max_parallel_workers", 1, 8, 1],
    ["max_parallel_workers_per_pool", 1, 8, 1],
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
  const toggles = ["route_named_accounts", "cross_account_failover"].map(name =>
    runtimeToggle(name, runtime[name], name + "Hint"));
  return runtimeForm(ctx, "runtimeAdvanced", () => ({
    ...Object.fromEntries(toggles.map(([input]) => [input.name, input.checked])),
    ...Object.fromEntries(limits.map(([name, input]) => [name, input.valueAsNumber])),
    agy_model: model.value.trim() || "default",
    quota_reserves: {
      ...runtime.quota_reserves,
      ...Object.fromEntries(reserves.map(([provider, input]) => [provider, input.valueAsNumber])),
    },
  }), h("div", {class: "runtime-fields"}, limits.map(([name, input]) => field(t(name), input))),
  toggles.map(([, control]) => control), field(t("agy_model"), model),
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
      data.routing_policies.map(value => h("option", {value}, t("policy_" + value))));
    const providers = data.providers.map(provider => {
      const input = h("input", {type: "checkbox", value: provider.name, checked: data.allowed_providers.includes(provider.name)});
      const agent = ctx.agents?.()?.find(item => item.id === provider.name);
      return [input, h("label", {class: "row"}, input, agentLabel(agent ?? {id: provider.name}))];
    });
    const verified = h("ul", {class: "stack tight", "aria-live": "polite"});
    const verify = button(t("verify"), () => void run(verify, error, async () => {
      verified.replaceChildren();
      const selected = providers.filter(([input]) => input.checked).map(([input]) => input.value);
      const result = await post("/api/onboarding/verify", {providers: selected, refresh_quota: true});
      verified.replaceChildren(...result.providers.map(item => h("li", null,
        agentLabel(ctx.agents?.()?.find(agent => agent.id === item.name) ?? {id: item.name}),
        " · ", item.message || t(item.admitted ? "verified" : "blockedPlan"))));
      await ctx.refresh();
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
      h("div", {class: "row"}, verify, review), verified, error);
  }).catch(problem => {
    if (problem.name !== "AbortError") content.replaceChildren(h("p", {class: "error"}, problem.message));
  });
  return h("div", {class: "stack"}, runtimeCards, content);
}

function clientConnections(ctx, refreshLegacy) {
  const tr = (en, turkish) => locale.lang === "tr" ? turkish : en;
  const base = "/api/integrations/";
  const modes = {
    skill_only: tr("Skill only · use the local CLI", "Yalnızca beceri · yerel CLI kullan"),
    multi_project_readonly: tr("Monitor multiple projects · no task submission", "Birden çok projeyi izle · görev veremez"),
    multi_project_workflows: tr("Assign tasks and receive results across projects", "Birden çok projede görev ver ve sonuç al"),
  };
  const root = h("section", {class: "card stack client-connections"}, t("loading"));
  const error = errorBox();
  const receipt = h("p", {role: "status", class: "wrap"});
  const key = "oksoko.connection";
  let saved = {};
  try { saved = JSON.parse(localStorage.getItem(key)) || {}; } catch {}
  const backup = h("input", {value: saved.backup || "", autocomplete: "off", maxlength: 49});
  let profile, mode;
  function remember() {
    saved = {profile: profile.value, mode: mode.value, backup: backup.value};
    try { localStorage.setItem(key, JSON.stringify(saved)); } catch {}
  }
  async function review(undo, writable) {
    const body = undo ? {backup_id: backup.value.trim()} : {profile: profile.value, mode: mode.value};
    if (!undo) remember();
    const plan = await post(base + (undo ? "rollback-preview" : "client-preview"), body);
    if (ctx.signal.aborted || (undo ? body.backup_id !== backup.value.trim()
      : body.profile !== profile.value || body.mode !== mode.value)) return;
    const failure = errorBox();
    const hasMutations = plan.changes.some(item => item.action !== "retain");
    const retained = Array.isArray(plan.retained_keys) ? plan.retained_keys : [];
    const confirm = primary(undo ? tr("Restore backup", "Yedeği geri yükle") :
      tr("Back up and apply", "Yedekle ve uygula"), () => void run(confirm, failure, async () => {
      const result = await post(base + (undo ? "rollback" : "client-apply"),
        {...body, confirmed: true, revision: plan.revision});
      if (ctx.signal.aborted) return;
      dialog.close();
      backup.value = result.backup_id;
      remember();
      const retainedAfter = Array.isArray(result.retained_keys) ? result.retained_keys : [];
      receipt.textContent = (undo ? tr("Restored · ", "Geri yüklendi · ") : tr("Backup ID · ", "Yedek kimliği · "))
        + result.backup_id
        + (undo && retainedAfter.length ? " · " + tr("Owner key retained: ", "Sahip anahtarı korundu: ") + retainedAfter.join(", ") : "");
      await Promise.all([load(), refreshLegacy()]);
    }), {disabled: !writable || plan.blocked || !plan.revision || !hasMutations});
    const actions = {create: tr("Create", "Oluştur"), update: tr("Update", "Güncelle"), repair: tr("Repair", "Onar"),
      blocked: t("blocked"), remove: t("int_remove"), restore: tr("Restore", "Geri yükle"),
      restore_entry: tr("Restore Oksoko entry", "Oksoko kaydını geri yükle"),
      retain: tr("Retain owner key", "Sahip anahtarını koru")};
    const dialog = showDialog(t("preview"), h("div", {class: "stack"},
      h("strong", {class: "wrap"}, undo ? body.backup_id : body.profile + " · " + modes[body.mode]),
      plan.changes.length ? h("ul", null, plan.changes.map(item =>
        h("li", {class: "wrap"}, actions[item.action] ?? item.action, " · ", item.path))) : t("int_unchanged"),
      undo && !hasMutations && plan.changes.length > 0 && h("p", {class: "muted"}, t("int_unchanged")),
      undo && retained.length > 0 && h("p", {class: "muted"}, tr(
        "Shared external owner key is retained at its private path and will not be moved or deleted.",
        "Ortak dış sahip anahtarı özel yolunda korunur; taşınmaz veya silinmez.",
      )),
      plan.blocked && h("p", {class: "error"}, tr("Unsafe file. No changes will be made.", "Güvenli olmayan dosya. Değişiklik yapılmayacak.")),
      failure, confirm));
    ctx.signal.addEventListener("abort", () => dialog.close(), {once: true});
  }
  async function load() {
    const data = await get(base + "clients");
    if (ctx.signal.aborted) return;
    const checks = h("div", {class: "stack tight", "aria-live": "polite"});
    const probe = h("div", {role: "status", class: "stack tight"});
    const test = button(tr("Test local connection", "Yerel bağlantıyı sına"), () => void run(test, error, async () => {
      remember();
      const selected = {profile: profile.value, mode: mode.value};
      const result = await withSelectionLocked(() => post(base + "client-check", selected));
      if (ctx.signal.aborted || selected.profile !== profile.value || selected.mode !== mode.value) return;
      const line = (label, ok) => h("p", null, label, " · ", t(ok == null ? "unverified" : ok ? "passed" : "failed"));
      probe.replaceChildren(...(selected.mode === "skill_only" ? [line("CLI", result.cli)] :
        [line("MCP", result.mcp), line(tr("Selected tools", "Seçili yetkinin araçları"), result.tools)]),
        line(tr("New client session", "Yeni istemci oturumu"), result.client_session_verified || null));
    }));
    const current = () => data.profiles.find(p => p.profile_id === profile.value);
    function display() {
      probe.replaceChildren();
      const client = current();
      mode.disabled = preview.disabled = test.disabled = !client;
      if (!client) {
        checks.replaceChildren(tr("Select a client profile to preview access. No project is required.",
          "Erişimi önizlemek için bir istemci profili seçin. Proje gerekmez."));
        return;
      }
      const skill = client.skills.length > 0 && client.skills.every(s => s.status === "current");
      const cli = mode.value === "skill_only";
      const tasks = mode.value === "multi_project_workflows";
      const configured = client.mcp.status === "current" && client.mcp.mode === mode.value;
      const incompatible = !cli && client.mcp.status === "incompatible";
      const blocked = client.skills.some(s => s.status === "blocked") || client.mcp.status === "blocked";
      const stronger = client.mcp.mode === "multi_project_workflows" && mode.value === "multi_project_readonly";
      preview.disabled = blocked || stronger || incompatible;
      test.disabled = blocked || stronger || incompatible;
      checks.replaceChildren(...[
        h("p", null, tr("Selected access", "Seçilen erişim"), " · ", modes[mode.value]),
        h("p", {class: "muted"}, tr("Discovery and preview grant no access. Confirm the preview to change local files.",
          "Keşif ve önizleme erişim izni vermez. Yerel dosyaları değiştirmek için önizlemeyi onaylayın.")),
        h("p", null, tr("Existing MCP", "Mevcut MCP"), " · ", modes[client.mcp.mode] ??
          (client.mcp.mode === "project_bound" ? tr("Single project", "Tek proje") :
            client.mcp.status === "missing" ? t("int_absent") : t("unverified"))),
        blocked && h("p", {class: "error"}, tr("Blocked profile. Check file access or choose another profile.",
          "Profil engelli. Dosya erişimini kontrol edin veya başka profil seçin.")),
        incompatible && h("p", {class: "error"}, tr("Check the existing MCP connection and owner key before updating.",
          "Güncellemeden önce mevcut MCP bağlantısını ve sahip anahtarını kontrol edin.")),
        tasks && h("p", null, tr("MCP tasks use project routing. Setup uses the local CLI for a selected account.",
          "MCP görevleri proje yönlendirmesini kullanır. Kurulum seçili hesap için yerel CLI’ı kullanır.")),
        stronger && h("p", {class: "error"}, tr("Existing task access is protected. Monitoring would replace it.",
          "Mevcut görev erişimi korunuyor. İzleme bu erişimi değiştirir.")),
        h("p", null, "Skill · ", t(skill ? "int_current" : "int_update")),
        !cli && h("p", null, tr("MCP configuration", "MCP yapılandırması"), " · ", t(configured ? "int_current" : "int_update")),
        cli && client.mcp.status !== "missing" && h("p", {class: "error"}, tr("Existing MCP access stays active. Skill installation does not revoke it.",
          "Mevcut MCP erişimi etkin kalır. Beceri kurulumu bunu iptal etmez.")),
        tasks && h("p", null, tr("Local work queue", "Yerel iş kuyruğu"), " · ", t(data.queue_running ? "ready" : "blocked")),
        h("p", {class: "muted"}, cli ? tr("In a new client session, ask the Skill to run a local CLI status check. Session access is unverified.",
          "Yeni istemci oturumunda beceriden yerel CLI durum kontrolü isteyin. Oturum erişimi doğrulanmadı.") :
          tr("Restart the client and check Skill discovery, MCP connection and tools there. The panel cannot verify the session. File writes need separate approval.",
            "İstemciyi yeniden başlatıp beceri keşfini, MCP bağlantısını ve araçları orada kontrol edin. Panel oturumu doğrulayamaz. Dosya yazma ayrıca onay gerektirir.")),
      ].filter(Boolean));
    }
    const restored = data.profiles.some(p => p.profile_id === saved.profile);
    const initial = restored ? saved.profile : data.profiles.length === 1 && !saved.profile ? data.profiles[0].profile_id : "";
    profile = h("select", {value: initial, onchange: () => {
      mode.value = "skill_only";
      remember();
      display();
    }}, !initial && h("option", {value: "", disabled: true}, tr("Choose a profile", "Profil seçin")),
    data.profiles.map(p => h("option", {value: p.profile_id}, p.profile_id)));
    mode = h("select", {value: restored && Object.hasOwn(modes, saved.mode) ? saved.mode : "skill_only",
      onchange: () => { remember(); display(); }},
      Object.entries(modes).map(([value, label]) => h("option", {value}, label)));
    async function withSelectionLocked(action) {
      const controls = [profile, mode, recheck];
      controls.forEach(control => { control.disabled = true; });
      try { return await action(); }
      finally { controls.forEach(control => { control.disabled = false; }); }
    }
    const preview = primary(t("preview"), () => void run(preview, error,
      () => withSelectionLocked(() => review(false, data.writable))));
    const undo = button(tr("Preview rollback", "Geri almayı önizle"), () => void run(undo, error, () => review(true, data.writable)));
    const recheck = button(t("recheckDetection"), () => void run(recheck, error, load));
    const resume = button(t("setup"), () => void run(resume, error, ctx.reopenSetup));
    root.replaceChildren(field(tr("Client profile", "İstemci profili"), profile), field(tr("Access", "Erişim"), mode),
      checks, probe, h("div", {class: "row"}, preview, test, recheck, ctx.reopenSetup && resume), receipt,
      h("details", null, h("summary", null, tr("Undo a change", "Değişikliği geri al")),
        field(tr("Backup ID", "Yedek kimliği"), backup), undo));
    display();
  }
  void load().catch(problem => { root.replaceChildren(); showError(error, problem); });
  return h("div", {class: "stack"}, root, error);
}

function integrations(ctx) {
  const error = errorBox();
  const cards = h("div", {class: "settings-grid"});
  const project = h("select", {onchange: () => void refresh().catch(problem => showError(error, problem))},
    h("option", {value: ""}, t("integrationSelect")));
  const names = {claude: "Claude Code", codex: "Codex", agy: "Antigravity"};
  const base = "/api/integrations/";
  let generation = 0;

  async function review(body, writable) {
    const plan = await post(base + "preview", body);
    if (ctx.signal.aborted || (body.project_id && body.project_id !== project.value)) return;
    const failure = errorBox();
    const confirm = primary(t("int_" + plan.action), () => void run(confirm, failure, async () => {
      const endpoint = body.action === "remove" ? "remove" : "apply";
      await post(base + endpoint, {...body, confirmed: true, revision: plan.revision});
      dialog.close();
      await refresh();
    }), {disabled: !writable || plan.action === "unchanged"});
    const diff = typeof plan.diff === "string" ? plan.diff : JSON.stringify(plan.diff, null, 2);
    const dialog = showDialog(t("preview"), h("div", {class: "stack"},
      h("strong", null, plan.target), h("pre", null, diff), failure, confirm));
    const close = () => dialog.close();
    ctx.signal.addEventListener("abort", close, {once: true});
    dialog.addEventListener("close", () => ctx.signal.removeEventListener("abort", close), {once: true});
  }

  async function refresh() {
    const request = ++generation;
    const id = project.value;
    cards.replaceChildren(h("p", {role: "status"}, t("loading")));
    const data = await get(base + "status" + (id ? "?project_id=" + encodeURIComponent(id) : ""));
    if (ctx.signal.aborted || request !== generation) return;
    cards.replaceChildren(...Object.entries(data.clients).map(([client, card]) => {
      const rows = ["skill", "mcp"].map(kind => {
        const state = card[kind];
        const badge = state.error ? "int_unavailable" : !state.installed ? "int_absent" :
          state.current === null ? "int_installed" : state.current ? "int_current" : "int_update";
        function actionButton(action, label) {
          const body = {client, kind, action, ...(kind === "mcp" && id ? {project_id: id} : {})};
          const btn = button(t(label), () => void run(btn, error, () => review(body, data.writable)),
            {disabled: !!state.error || (action === "install" && kind === "mcp" && !id)});
          return btn;
        }
        return h("div", {class: "stack tight"}, h("div", {class: "row"},
          h("strong", null, kind === "skill" ? "Oksoko Skill" : "MCP"), pill(t(badge), state.current ? "ok" : "neutral")),
        h("div", {class: "row"},
          !state.current && actionButton("install", state.installed ? "int_previewUpdate" : "int_previewInstall"),
          state.installed && actionButton("remove", "int_previewRemove")));
      });
      return h("section", {class: "card stack"}, h("h2", null, names[client]), rows);
    }));
  }

  void get("/api/projects").then(data => {
    if (ctx.signal.aborted) return;
    project.append(...data.projects.map(item => h("option", {value: item.id}, item.name)));
    return refresh();
  }).catch(problem => showError(error, problem));
  return h("div", {class: "stack"}, clientConnections(ctx, refresh),
    h("details", null, h("summary", null, locale.lang === "tr" ? "Tek proje ve kaldırma" : "Single project and removal"),
      field(t("integrationProject"), project), cards, error));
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
  const integrationNotice = summary => {
    const count = summary?.needs_attention_count;
    if (!Number.isSafeInteger(count) || count <= 0) return null;
    const key = "updateIntegrationsReview";
    const notice = hasTranslation(key) ? t(key, {count}) :
      `Check Skill/MCP settings for ${count} client profile${count === 1 ? "" : "s"} with`;
    const children = [pill(t("needs_review"), "warn"), " ", notice, " ", h("code", null, "oksoko integrate --audit")];
    const blocked = summary?.blocked_count;
    if (Number.isSafeInteger(blocked) && blocked > 0) {
      children.push(" ", hasTranslation("updateIntegrationsBlocked") ? t("updateIntegrationsBlocked", {count: blocked}) :
        `${blocked} blocked file${blocked === 1 ? "" : "s"} need review before applying.`);
    }
    return h("p", null, ...children);
  };
  const renderUpdate = result => {
    if (ctx.signal.aborted) return;
    const version = result.latest_version;
    const apply = result.apply_supported && result.status === "available" && version &&
      primary(t("applyUpdate"), () => {
        const error = errorBox();
        const confirm = primary(t("applyUpdate"), () => void run(confirm, error, async () => {
          const applied = await post("/api/update/apply", {version, confirm: true});
          dialog.close();
          update.replaceChildren(h("p", null, t("updateApplied", {version: applied.version})));
          const notice = integrationNotice(applied?.client_integrations);
          if (notice) update.append(notice);
        }));
        const dialog = showDialog(t("applyUpdate"), h("div", {class: "stack"},
          h("p", null, t("confirmUpdate", {version})), error, confirm));
        const close = () => dialog.close();
        ctx.signal.addEventListener("abort", close, {once: true});
        dialog.addEventListener("close", () => ctx.signal.removeEventListener("abort", close), {once: true});
      });
    const releaseUrl = typeof result.release_url === "string" &&
      result.release_url.startsWith("https://github.com/oksoko-ai/oksoko/releases/tag/v") ? result.release_url : null;
    const manual = result.status === "available" && version && !result.apply_supported ? h("div", {class: "stack tight"},
      h("p", {class: "muted"}, t("updateManualHint")),
      releaseUrl && h("a", {href: releaseUrl, class: "button copper", target: "_blank", rel: "noopener noreferrer"},
        t("openRelease"))) : null;
    update.replaceChildren(...[
      h("p", null, t("installed"), " · ", result.current_version),
      h("p", null, t("available"), " · ", version || t("unknown")),
      integrationNotice(result.client_integrations), apply, manual].filter(Boolean));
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

const connectorParameters = {
  repo_info: ["repo"], list_issues: ["repo", "limit"], get_issue: ["repo", "number"],
  list_pull_requests: ["repo", "limit"], get_pull_request: ["repo", "number"],
  create_issue: ["repo", "title", "body"], comment_issue: ["repo", "number", "body"],
  read_issue: ["project", "iid"], read_merge_request: ["project", "iid"], fetch_page: ["url"],
  get: ["url"], post: ["url", "jsonBody"], put: ["url", "jsonBody"],
  patch: ["url", "jsonBody"], delete: ["url", "jsonBody"],
};

function connectorDialog(ctx, projectId, connector, action) {
  const error = errorBox();
  const result = h("div", {class: "stack", "aria-live": "polite"});
  const parameters = connectorParameters[action].map(name => {
    const multiline = name === "body" || name === "jsonBody";
    const numeric = ["limit", "number", "iid"].includes(name);
    const input = h(multiline ? "textarea" : "input", {
      required: !["limit", "jsonBody"].includes(name) && (name !== "body" || action === "comment_issue"),
      type: numeric ? "number" : name === "url" ? "url" : null,
      min: numeric ? 1 : null, max: name === "limit" ? 100 : null, autocomplete: "off", spellcheck: "false",
    });
    return {name, input, numeric};
  });
  let revision = 0;
  const preview = primary(t("preview"), null, {type: "submit"});
  const clear = () => {
    revision++;
    result.replaceChildren();
    showError(error, null);
  };
  const render = (label, data) => h("div", {class: "stack tight"},
    h("strong", null, t(label)), h("pre", {class: "wrap", tabindex: "0"}, JSON.stringify(data, null, 2)));
  const form = h("form", {class: "stack", oninput: clear, onsubmit: event => {
    event.preventDefault();
    void run(preview, error, async () => {
      clear();
      const current = revision;
      const params = {};
      for (const {name, input, numeric} of parameters) {
        if (!input.value) continue;
        if (name === "jsonBody") {
          try {
            params.body = JSON.parse(input.value);
          } catch {
            throw new Error(t("connectorInvalidJson"));
          }
        } else {
          params[name] = numeric ? input.valueAsNumber : input.value;
        }
      }
      const request = {project_id: projectId, connector, action, params};
      const review = await post("/api/connectors/preview", request);
      if (!dialog.open || current !== revision) return;
      const approval = h("input", {type: "checkbox"});
      const execute = primary(t("connectorRun"), () => void run(execute, error, async () => {
        if (current !== revision || (review.requires_approval && !approval.checked)) return;
        const body = review.requires_approval ? {...request, approval_token: review.approval_token} : request;
        result.replaceChildren(h("p", {role: "status"}, t("loading")));
        preview.disabled = true;
        try {
          const response = await post("/api/connectors/execute", body);
          if (dialog.open && current === revision) result.replaceChildren(render("connectorResult", response.result));
        } finally {
          if (current === revision && result.firstChild?.getAttribute("role") === "status") result.replaceChildren();
          preview.disabled = false;
        }
      }), {disabled: review.requires_approval});
      approval.addEventListener("change", () => { execute.disabled = !approval.checked; });
      result.replaceChildren(...[render("preview", review.preview),
        review.requires_approval && field(t("connectorApprove"), approval), execute].filter(Boolean));
    });
  }}, parameters.map(({name, input}) => field(t("connectorParam_" + name), input)), preview);
  const dialog = showDialog(t("connectorAction_" + action), h("div", {class: "stack"}, form, result, error));
  const close = () => dialog.close();
  ctx.signal.addEventListener("abort", close, {once: true});
  dialog.addEventListener("close", () => ctx.signal.removeEventListener("abort", close), {once: true});
}

function connectors(ctx) {
  const error = errorBox();
  const cards = h("div", {class: "stack"});
  const hostInput = h("textarea", {rows: 2, autocomplete: "off", spellcheck: "false"});
  const save = primary(t("save"), null, {type: "submit", disabled: true});
  const hostForm = h("form", {class: "stack tight", onsubmit: event => {
    event.preventDefault();
    void run(save, error, async () => {
      const hosts = hostInput.value.split(/[\s,]+/).filter(Boolean);
      const data = await post("/api/connectors/custom-api/hosts", {hosts});
      hostInput.value = data.hosts.join("\n");
      ctx.toast(t("connectorHostsSaved"));
    });
  }}, field(t("connectorHosts"), hostInput), h("p", {class: "muted"}, t("connectorHostHint")), save);

  let version = 0;
  let hostsLoaded = false;
  const project = h("select", {disabled: true, onchange: () => void refresh()});
  function connectorCard(item, projectId, writable) {
    const id = item.connector_id;
    let status;
    if (id === "github") {
      const label = !item.available ? "connectorGhMissing"
        : item.authenticated ? "connectorGhReady" : "connectorGhNeedsAuth";
      status = pill(t(label), item.authenticated ? "ok" : "neutral");
    } else if (id === "gitlab") {
      status = pill(t("connectorPinned", {host: item.host}));
    }
    const actions = item.allowed_actions.map(action => {
      let granted = item.authorized_actions.includes(action);
      const label = t("connectorAction_" + action);
      const open = button(label, () => connectorDialog(ctx, projectId, id, action),
        {disabled: !writable || !projectId || !granted});
      const grant = h("input", {type: "checkbox", checked: granted, disabled: !projectId || !writable,
        "aria-label": t("connectorGrantAction", {action: label}), onchange: () => void run(grant, error, async () => {
          open.disabled = true;
          try {
            const data = await post("/api/connectors/grant", {
              project_id: projectId, connector: id, action, granted: grant.checked,
            });
            granted = data.granted;
          } finally {
            grant.checked = granted;
            open.disabled = !granted;
          }
        })});
      return h("div", {class: "row"}, grant, open);
    });
    return h("section", {class: "card stack tight"},
      h("div", {class: "row between"}, h("h2", null, t("connector_" + id)), status),
      id === "custom_api" && hostForm,
      h("div", {class: "row"}, actions));
  }

  async function refresh() {
    const current = ++version;
    const projectId = project.value;
    cards.inert = true;
    showError(error, null);
    try {
      const data = await get("/api/connectors/status" + (projectId ? "?project_id=" + encodeURIComponent(projectId) : ""));
      if (ctx.signal.aborted || current !== version) return;
      if (!hostsLoaded) {
        hostInput.value = data.custom_api_hosts.join("\n");
        save.disabled = hostInput.disabled = !data.writable;
        hostsLoaded = true;
      }
      cards.replaceChildren(...data.connectors.map(item => connectorCard(item, projectId, data.writable)));
      cards.inert = false;
    } catch (problem) {
      if (!ctx.signal.aborted && current === version) showError(error, problem);
    }
  }

  void get("/api/projects").then(({projects}) => {
    if (ctx.signal.aborted) return;
    project.replaceChildren(...projects.map(item => h("option", {value: item.id}, item.name)));
    if (projects.some(item => item.id === store.projectId)) project.value = store.projectId;
    project.disabled = !projects.length;
    if (!projects.length) project.append(h("option", {value: ""}, t("noProjects")));
    return refresh();
  }).catch(problem => { if (!ctx.signal.aborted) showError(error, problem); });
  return h("section", {class: "stack"}, h("div", {class: "card stack tight"},
    field(t("project"), project), h("p", {class: "muted"}, t("connectorProcessLifetime")),
    h("p", {class: "muted"}, t("connectorGrantHint"))), error, cards);
}

function maintenanceAction(label, error, action, disabled = false) {
  const control = button(t(label), () => void run(control, error, action), {disabled});
  return control;
}

function scopedSettings(ctx, render, globalLabel) {
  const error = errorBox();
  const body = h("div", {class: "stack"});
  const project = h("select");
  void get("/api/projects").then(({projects}) => {
    if (ctx.signal.aborted) return;
    const select = () => {
      const item = projects.find(row => row.id === project.value);
      body.replaceChildren(render(project.value, item?.writable ?? projects[0]?.writable, error));
    };
    project.append(...projects.map(item => h("option", {value: item.id}, item.name)),
      h("option", {value: ""}, t(globalLabel)));
    if (projects.some(item => item.id === store.projectId)) project.value = store.projectId;
    project.addEventListener("change", select);
    select();
  }).catch(problem => showError(error, problem));
  return h("section", {class: "stack"}, field(t("project"), project), error, body);
}

function memory(ctx) {
  return scopedSettings(ctx, (id, writable, error) => {
    const scope = id ? {project_id: id} : {};
    const layers = id ? ["allLayers", "personal", "workspace", "conversation", "operational"] : ["personal", "conversation"];
    const layer = h("select", null, layers.map(value => h("option", {value}, t("mem_" + value))));
    const query = h("input", {type: "search", maxlength: 512, disabled: !id});
    const rows = h("div", {class: "stack"});
    const conflicts = h("div", {class: "stack"});
    const status = h("select", null, ["pending", "resolved", "dismissed", "all"].map(value =>
      h("option", {value}, t("review_" + value))));
    const action = (key, callback) => maintenanceAction(key, error, callback, writable === false);
    let revision = 0;
    let conflictRevision = 0;

    function editor(entry) {
      const failure = errorBox();
      const editLayers = id ? ["workspace", "personal"] : ["personal"];
      const target = h("select", {value: entry?.layer || (editLayers.includes(layer.value) ? layer.value : editLayers[0]),
        disabled: !!entry}, editLayers.map(value => h("option", {value}, t("mem_" + value))));
      const key = h("input", {value: entry?.id || "", disabled: !!entry, maxlength: 128});
      const value = h("textarea", {value: entry?.value || "", rows: 5});
      const save = maintenanceAction("save", failure, async () => {
        await post("/api/memory", {...scope, layer: target.value, key: key.value, value: value.value,
          ...(entry && {expected_version: entry.version})});
        dialog.close();
        await refresh();
        await review();
      });
      const dialog = showDialog(t(entry ? "edit" : "memCreate"), h("div", {class: "stack"},
        field(t("memLayer"), target), field(t("memKey"), key), field(t("memValue"), value), failure, save));
      ctx.signal.addEventListener("abort", () => dialog.close(), {once: true});
    }

    async function refresh() {
      const current = ++revision;
      const params = new URLSearchParams(scope);
      if (layer.value !== "allLayers") params.set("layer", layer.value);
      if (query.value.trim()) params.set("query", query.value.trim());
      const data = await get("/api/memory?" + params);
      if (ctx.signal.aborted || current !== revision) return;
      const entries = data.results || data.entries;
      rows.replaceChildren(...entries.map(entry => {
        const clearChat = entry.layer === "conversation" && !data.results;
        const erase = async () => {
          if (!window.confirm(t("memConfirm", {key: entry.id}))) return;
          if (clearChat) await post("/api/chats/" + encodeURIComponent(entry.id) + "/clear-memory", {...scope, confirmed: true});
          else await remove("/api/memory/" + encodeURIComponent(entry.id), {...scope, layer: entry.layer, confirmed: true});
          await refresh();
          await review();
        };
        return h("article", {class: "card stack tight"}, h("strong", null, entry.source_ref || entry.id),
          h("small", null, t("mem_" + entry.layer)),
          h("pre", {class: "wrap"}, entry.snippet ?? entry.value ?? JSON.stringify(entry, null, 2)),
          h("div", {class: "row"}, entry.version && action("edit", () => editor(entry)),
            (entry.version || clearChat) && action(clearChat ? "memClearChat" : "memDelete", erase)));
      }));
      if (!entries.length) rows.append(h("p", null, t("noResults")));
    }

    async function review() {
      if (!id) return;
      const current = ++conflictRevision;
      const data = await get("/api/memory/conflicts?" + new URLSearchParams({...scope, status: status.value}));
      if (ctx.signal.aborted || current !== conflictRevision) return;
      conflicts.replaceChildren(...data.conflicts.map(item => h("article", {class: "card stack tight"},
        h("strong", null, item.left_id + " / " + item.right_id), h("small", null, item.reason),
        item.stale && h("p", null, t("memStale")), item.status === "pending" && h("div", {class: "row"},
          ["keep_left", "keep_right", "keep_both", "dismiss"].map(choice => maintenanceAction("review_" + choice, error, async () => {
            await post("/api/memory/conflicts/" + encodeURIComponent(item.conflict_id) + "/resolve", {...scope, action: choice});
            await review();
            await refresh();
          }, writable === false || (item.stale && ["keep_left", "keep_right"].includes(choice))))))));
      if (!data.conflicts.length) conflicts.append(h("p", null, t("noResults")));
    }
    layer.onchange = () => void refresh().catch(problem => showError(error, problem));
    status.onchange = () => void review().catch(problem => showError(error, problem));
    void Promise.all([refresh(), review()]).catch(problem => showError(error, problem));
    return h("div", {class: "stack"}, field(t("memLayer"), layer), id && field(t("memQuery"), query),
      h("div", {class: "row"}, maintenanceAction("memBrowse", error, refresh), action("memCreate", () => editor()),
        h("a", {class: "button", href: "/api/memory/export?" + new URLSearchParams(scope), download: "memory.json"}, t("memExport"))),
      rows, id && h("section", {class: "stack"}, h("h2", null, t("memConflicts")), field(t("memStatus"), status), conflicts));
  }, "memGlobal");
}

function journal(ctx) {
  const paths = h("section", {class: "card stack"}, h("h2", null, t("systemPaths")));
  const failure = errorBox();
  void get("/api/system/paths").then(data => {
    if (ctx.signal.aborted) return;
    for (const root of data.paths) paths.append(h("div", {class: "stack tight"}, h("strong", null, root.path),
      h("span", null, [root.kind, root.classification, root.permissions, root.source].filter(Boolean).join(" · ")),
      root.ownership && h("small", null, root.ownership.created_by_oksoko ? t("pathOwned") : t("pathAdopted"))));
    paths.append(...["backup", "restore", "uninstall"].map(key => h("p", null, t("path_" + key))),
      h("small", null, data.guidance.documentation));
  }).catch(problem => showError(failure, problem));

  const events = scopedSettings(ctx, (id, writable, error) => {
    const scope = id ? {project_id: id} : {all_projects: "1"};
    const type = h("input");
    const task = h("input");
    const since = h("input", {type: "datetime-local"});
    const before = h("input", {type: "datetime-local"});
    const rows = h("div", {class: "stack tight"});
    const preview = h("div", {role: "status"});
    const pagination = h("div");
    const download = h("a", {class: "button", download: "journal.jsonl"}, t("journalExport"));
    const summary = () => {
      const params = new URLSearchParams(scope);
      if (task.value.trim()) params.set("task_id", task.value.trim());
      if (since.value) params.set("since", new Date(since.value).toISOString());
      download.href = "/api/logs/export?" + params;
    };
    summary();
    since.oninput = summary;
    let revision = 0;
    function reset() {
      revision++;
      pagination.replaceChildren();
      rows.replaceChildren();
      summary();
    }
    task.oninput = type.oninput = reset;
    async function load(after = 0) {
      const current = ++revision;
      const params = new URLSearchParams({...scope, after_id: after, limit: 50});
      if (type.value.trim()) params.set("type", type.value.trim());
      if (task.value.trim()) params.set("task_id", task.value.trim());
      const page = await get("/api/logs?" + params);
      if (ctx.signal.aborted || current !== revision) return;
      if (!after) rows.replaceChildren();
      rows.append(...page.events.map(event => h("details", {class: "card"},
        h("summary", null, event.created_at + " · " + event.event_type), h("pre", {class: "wrap"}, JSON.stringify(event, null, 2)))));
      if (!rows.childElementCount) rows.append(h("p", null, t("noResults")));
      pagination.replaceChildren();
      if (page.next_after_id != null) pagination.append(maintenanceAction("journalMore", error, () => load(page.next_after_id)));
    }
    before.oninput = () => preview.replaceChildren();
    const prune = maintenanceAction("journalPreview", error, async () => {
      if (!before.value) throw new Error(t("journalBefore"));
      const cutoff = before.value;
      const body = {before: new Date(cutoff).toISOString(), ...(id && {project_id: id})};
      const result = await post("/api/logs/prune", {...body, confirm: false});
      if (cutoff !== before.value) return;
      preview.replaceChildren(h("p", null, t("journalEligible", {count: result.count})));
      if (result.count) preview.append(maintenanceAction("journalConfirm", error, async () => {
        await post("/api/logs/prune", {...body, confirm: true});
        preview.replaceChildren();
        await load();
      }));
    }, writable === false);
    void load().catch(problem => showError(error, problem));
    return h("section", {class: "stack"}, h("div", {class: "card stack"}, field(t("journalType"), type),
      field(t("journalTask"), task), maintenanceAction("memBrowse", error, () => load()),
      field(t("journalSince"), since), download), rows, pagination,
      h("div", {class: "card stack"}, field(t("journalBefore"), before), prune, preview));
  }, "journalAll");
  return h("div", {class: "stack"}, events, paths, failure);
}

export function mountSettings(ctx) {
  const tabs = {general, telegram, routing, integrations, connectors, devices, memory, journal};
  const tabNames = Object.keys(tabs);
  const content = h("div", null);
  let active;
  let tabScope;
  ctx.signal.addEventListener("abort", () => tabScope?.abort(), {once: true});
  const buttons = new Map(tabNames.map(name => [name,
    button(t(name), () => { location.hash = "#/settings?tab=" + name; }, {"aria-pressed": "false"})]));
  const common = ["general", "telegram", "routing", "integrations", "devices"];
  const advancedNames = tabNames.filter(name => !common.includes(name));
  const advanced = h("details", null, h("summary", null, t("advanced")),
    h("div", {class: "row tab-actions"}, advancedNames.map(name => buttons.get(name))));
  const navigation = h("div", {class: "row tab-actions"},
    (locale.mode === "expert" ? tabNames : common).map(name => buttons.get(name)));
  function activateFromLocation() {
    const query = location.hash.split("?")[1] || "";
    const requested = new URLSearchParams(query).get("tab");
    const index = Math.max(0, tabNames.indexOf(requested));
    const name = tabNames[index];
    if (active === name) return;
    active = name;
    tabScope?.abort();
    tabScope = new AbortController();
    for (const [tab, item] of buttons) item.setAttribute("aria-pressed", String(tab === name));
    if (advancedNames.includes(name)) advanced.open = true;
    content.replaceChildren(tabs[name]({...ctx, signal: tabScope.signal}));
  }
  ctx.stage.append(h("section", {class: "view"}, h("h1", null, t("settings")), navigation,
    locale.mode === "simple" && advanced, content));
  window.addEventListener("hashchange", activateFromLocation, {signal: ctx.signal});
  activateFromLocation();
  return {};
}
