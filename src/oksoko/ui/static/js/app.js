import {consumeUnlockFragment, get, logout, onRelock, post, restoreSession, unlockKey, unlockPair} from "./api.js";
import {setupStateKey, showSetup} from "./components/setup-modal.js";
import {button, connectionBanner, copper, errorBox, field, h, pill, primary, showError} from "./dom.js";
import {applyPreferences, locale, t} from "./i18n.js";
import {svgIcon} from "./icons.js";
import {agentLink, route, routeParam, routes} from "./router.js";
import {chatQuery, isActive, jobGroup, saveChatLocation, savePendingMessages, settleStartedChats,
  startPolling, store} from "./store.js";
import {agentPill, mountAgents, starterAgents} from "./views/agents.js";
import {mountChat} from "./views/chat.js";
import {mountJobs} from "./views/jobs.js";
import {mountProjects} from "./views/projects.js";
import {mountSettings} from "./views/settings.js";

const app = document.getElementById("app");
const dialogs = document.getElementById("dialogs");
const toasts = document.getElementById("toasts");
const views = {chat: mountChat, jobs: mountJobs, projects: mountProjects, agents: mountAgents, settings: mountSettings};
const navIcons = {chat: "chat", jobs: "jobs", projects: "folder", agents: "cpu", settings: "settings"};
const navLabels = {chat: "navWork", jobs: "navJobs", projects: "navProjects", agents: "navAgents", settings: "settings"};
let panel;
let unlockScreen;
let unlockLanguage;
let authQueue = Promise.resolve();
let authPending = 0;

function toast(message, error = false) {
  const notice = h("div", {class: error ? "toast error row between" : "toast card"},
    h("span", {role: error ? "alert" : "status"}, message),
    error && button(t("close"), () => notice.remove(), {class: "button compact"}));
  if (error) toasts.append(notice);
  else {
    toasts.querySelector(".toast.card")?.remove();
    toasts.append(notice);
    setTimeout(() => notice.remove(), 5000);
  }
}

function languageToggle(action) {
  const mk = (code, label) => h("button", {
    type: "button",
    lang: code,
    "aria-label": label,
    "aria-pressed": String(locale.lang === code),
    onclick: () => { if (locale.lang !== code) action(code); },
  }, code.toUpperCase());
  return h("div", {class: "lang-toggle", role: "group", "aria-label": t("language")},
    mk("tr", "Türkçe"), mk("en", "English"));
}

function storedTheme() {
  try {
    return localStorage.getItem("oksoko.theme") === "dark" ? "dark" : "light";
  } catch {
    return "light";
  }
}

function themeToggle() {
  const toggle = button(null, () => {
    const theme = document.documentElement.dataset.theme === "dark" ? "light" : "dark";
    document.documentElement.dataset.theme = theme;
    try {
      localStorage.setItem("oksoko.theme", theme);
    } catch {
      // Storage can be blocked; the choice then lasts until reload.
    }
    render();
  }, {class: "button ghost compact theme-toggle"});
  function render() {
    const dark = document.documentElement.dataset.theme === "dark";
    const label = t(dark ? "themeLight" : "themeDark");
    toggle.setAttribute("aria-label", label);
    toggle.setAttribute("title", label);
    toggle.replaceChildren(svgIcon(dark ? "sun" : "moon", 16));
  }
  render();
  return toggle;
}

function closeDialogs() {
  for (const dialog of dialogs.querySelectorAll("dialog")) dialog.close();
  dialogs.replaceChildren();
}

function showUnlock(problem = null) {
  const error = errorBox();
  const keyError = errorBox();
  error.setAttribute("id", "pair-error");
  keyError.setAttribute("id", "key-error");
  const pair = h("input", {
    type: "text", class: "pair-input", required: true, maxlength: 9, placeholder: "ABCD-1234",
    autocapitalize: "characters", autocomplete: "one-time-code", spellcheck: "false",
    "aria-describedby": "pair-hint pair-error",
  });
  const key = h("input", {type: "password", required: true, autocomplete: "off", "aria-describedby": "key-error"});
  const advanced = h("details", null, h("summary", null, t("advancedKey")));

  function form(input, label, unlock, accent = "copper") {
    const submit = accent === "copper"
      ? copper([svgIcon("lock", 16), t("unlock")], null, {type: "submit", class: "button copper unlock-submit"})
      : primary(t("unlockWithKey"), null, {type: "submit", class: "button primary unlock-submit"});
    return h("form", {class: "stack tight", onsubmit: event => {
      event.preventDefault();
      if (authPending) return;
      const value = input.value.trim();
      void authenticate(() => unlock(value), false, input === key);
    }}, field(t(label), input), input === key ? keyError : error, submit);
  }

  const toggle = languageToggle(lang => {
    unlockLanguage = lang;
    applyPreferences({lang});
    showUnlock();
  });
  advanced.append(h("p", {class: "muted"}, t("accessKeyHelp")), form(key, "accessKey", unlockKey, "primary"));
  const card = h("section", {class: "card"},
    h("div", {class: "row between"},
      h("div", {class: "unlock-brand"}, svgIcon("logo", 32), h("h1", {class: "unlock-title"}, "Oksoko")),
      h("div", {class: "row"}, themeToggle(), toggle)),
    h("p", {class: "muted", id: "pair-hint"}, t("pairHint"), " ", t("pairHelp")),
    form(pair, "pairCode", unlockPair, "copper"),
    advanced);
  app.replaceChildren(h("main", {class: "unlock"}, card));
  unlockScreen = {error, keyError, forms: card.querySelectorAll("form")};
  showError(error, problem);
  setAuthBusy();
  if (!authPending) pair.focus();
}

function setAuthBusy() {
  for (const form of unlockScreen?.forms ?? []) {
    form.querySelector("button").disabled = authPending > 0;
  }
}

function authenticate(action, restoring = false, accessKeyForm = false) {
  if (unlockScreen) {
    showError(unlockScreen.error, null);
    showError(unlockScreen.keyError, null);
  }
  authPending++;
  setAuthBusy();
  authQueue = authQueue.then(async () => {
    try {
      await action();
      if (!panel) {
        const preferences = await get("/api/ui/preferences").catch(problem => {
          if (problem.status === 401 || problem.name === "AbortError") throw problem;
          return null;
        });
        if (preferences) applyPreferences(preferences);
        if (unlockLanguage) applyPreferences({lang: unlockLanguage});
        unlockLanguage = null;
        openPanel();
      } else {
        void panel.refresh();
      }
    } catch (problem) {
      if (restoring && problem.status === 401) clearSessionDrafts();
      if (problem.name !== "AbortError" && !(restoring && problem.status === 401)) {
        if (panel) toast(problem.message, true);
        else showError(accessKeyForm ? unlockScreen.keyError : unlockScreen.error, problem);
      }
    } finally {
      authPending--;
      setAuthBusy();
    }
  });
  return authQueue;
}

function clearSessionDrafts() {
  store.drafts.clear();
  store.pendingMessages.clear();
  savePendingMessages();
  store.folder = "";
  store.projectId = "";
}

function returnToUnlock(problem = null) {
  if (panel) {
    panel.session.abort();
    panel.viewScope?.abort();
    panel.stopPolling?.();
    panel = null;
  }
  closeDialogs();
  toasts.replaceChildren();
  clearSessionDrafts();
  store.chatId = null;
  store.chatWorkspace = "";
  if (route() === "chat") saveChatLocation();
  store.telegram = null;
  showUnlock(problem);
}

function openPanel() {
  const session = new AbortController();
  const stage = h("main", {class: "stage", id: "panel-content", tabindex: "-1"});
  const state = {
    session, jobs: [], chats: [], agents: null, clockSkew: false, telegramConfigured: null,
    codexQuotaConflict: false, codexQuotaSeatScopeUnverified: false,
    autoFailover: null, workError: null, agentError: null, connectionError: null,
  };
  const nav = h("nav", {class: "nav"});
  const railChats = h("section", {class: "rail-chats", "aria-label": t("recentChats")});
  const historyLabel = h("span");
  const historyMenu = h("details", {class: "history-menu", hidden: true},
    h("summary", null, svgIcon("history", 17), historyLabel), railChats);
  const sectionTitle = h("span");
  const jobSummary = h("div", {class: "work-summary", hidden: true});
  const pendingJobs = h("a", {href: "#/jobs?status=decision"});
  const runningJobs = h("a", {href: "#/jobs?status=active"});
  const workScope = h("span", null);
  let projectJobSummary = null;
  jobSummary.append(workScope, pendingJobs, runningJobs);
  historyMenu.addEventListener("keydown", event => {
    if (event.key === "Escape" && historyMenu.open) {
      historyMenu.open = false;
      historyMenu.firstElementChild.focus();
    }
  }, {signal: session.signal});
  document.addEventListener("pointerdown", event => {
    if (historyMenu.open && !historyMenu.contains(event.target)) historyMenu.open = false;
  }, {signal: session.signal});
  const mobileSettings = h("a", {class: "button ghost mobile-settings", href: "#/settings"},
    svgIcon("settings", 20));
  const failoverDot = h("span", {class: "rail-dot", "aria-hidden": "true"});
  const failoverLabel = h("span", null, t("autoHandoffOn"));
  const telegramStatus = h("div", {class: "rail-status-sub"});
  const railStatus = h("div", {class: "rail-status"},
    h("a", {class: "rail-status-line rail-status-link", href: "#/settings?tab=routing"}, failoverDot, failoverLabel),
    telegramStatus);
  const healthAgents = h("div", {class: "health-agents"});
  const activeJobs = pill(t("loading"), "neutral");
  activeJobs.setAttribute("aria-live", "polite");
  const controls = h("div", {class: "row health-controls"}, activeJobs);
  const connection = connectionBanner(() => refresh(true));
  const health = h("header", {class: "health"},
    h("div", {class: "section-title"}, svgIcon("logo", 24), sectionTitle),
    healthAgents, historyMenu, controls, mobileSettings, connection.element);
  const rail = h("aside", {class: "rail"},
    h("div", {class: "brand"}, svgIcon("logo", 24), h("span", null, "Oksoko")),
    nav,
    railStatus);
  const shell = h("div", {class: "shell"},
    h("a", {class: "skip-link", href: "#panel-content", onclick: event => {
      event.preventDefault();
      stage.focus();
    }}, t("skipToContent")), rail, health, h("div", {class: "workspace"}, jobSummary, stage));
  app.replaceChildren(shell);
  unlockScreen = null;
  panel = state;

  let healthTask;
  let slowTask;
  let nextSlowRefresh = 0;
  let agentsProject;
  let chatTask;
  let chatWorkspace;
  let nextChatRefresh = 0;
  let preferencesTask;
  let lockTask;
  let lastSetupKey;
  let setupDialog;
  let setupReady = false;
  let telegramChecked = false;
  let displayedAgents;
  let displayedLanguage;
  let agentLabels;
  let jobLabel;
  let chatListSignature;
  let workLoaded = false;

  function activeCount() {
    return state.jobs.filter(isActive).length;
  }

  function renderJobSummary() {
    const now = Date.now();
    const canApprove = job => job.status === "awaiting_approval" && Boolean(job.approval?.digest)
      && Date.parse(job.run_at) > now;
    const canReview = job => job.status === "succeeded" && Boolean(job.review?.digest)
      && job.review.passed == null;
    const decisions = state.jobs.filter(job => canApprove(job) || canReview(job)).length
      + (projectJobSummary?.decisions ?? 0);
    const running = state.jobs.filter(job => jobGroup(job) === "active").length
      + (projectJobSummary?.running ?? 0);
    const available = workLoaded && !state.workError;
    jobSummary.hidden = state.route !== "chat";
    pendingJobs.hidden = !available || !decisions;
    runningJobs.hidden = !available || !running;
    workScope.textContent = t(available && (decisions || running) ? "loadedJobs" : "jobsOverview");
    pendingJobs.textContent = t("pendingDecisionsCount", {count: decisions});
    runningJobs.textContent = t("runningJobsCount", {count: running});
    if (!available || (!decisions && !running)) {
      workScope.replaceChildren(h("a", {href: "#/jobs"}, t("jobsOverview")));
    }
  }

  function openChat(id) {
    historyMenu.open = false;
    settleStartedChats(id ? [id] : undefined);
    store.chatId = id;
    saveChatLocation();
    if (state.route !== "chat") return;
    state.view?.selectChat?.(id);
    renderRailChats();
  }

  function renderRailChats() {
    const nextSignature = JSON.stringify([
      locale.lang,
      state.route,
      store.chatId,
      store.chatWorkspace,
      state.chats.map(item => [item.id, item.title]),
    ]);
    if (chatListSignature === nextSignature) return;
    chatListSignature = nextSignature;
    railChats.setAttribute("aria-label", t("recentChats"));
    const header = h("div", {class: "rail-chats-head"},
      h("span", {class: "rail-section-label"}, t("recentChats")),
      h("button", {
        type: "button",
        class: "rail-new-chat",
        title: t("newChat"),
        "aria-label": t("newChat"),
        onclick: () => openChat(null),
      }, svgIcon("plus", 14)));
    const list = h("div", {class: "rail-chat-list"},
      state.chats.length
        ? state.chats.map(item => h("button", {
          type: "button",
          class: "rail-chat-item",
          title: item.title,
          "aria-pressed": String(state.route === "chat" && item.id === store.chatId),
          onclick: () => openChat(item.id),
        }, h("span", {class: "rail-chat-title"}, item.title)))
        : h("p", {class: "rail-chat-empty"}, t("noChats")));
    railChats.replaceChildren(header, list);
  }

  function syncChats(nextChats) {
    if (Array.isArray(nextChats)) state.chats = nextChats;
    const link = nav.querySelector("a");
    if (link) {
      const query = new URLSearchParams();
      if (store.chatId) query.set("id", store.chatId);
      if (store.chatWorkspace) query.set("workspace", store.chatWorkspace);
      link.href = "#/chat" + (query.size ? "?" + query : "");
    }
    renderRailChats();
  }

  function renderRailStatus() {
    const tgKnown = state.telegramConfigured !== null;
    const tgOn = Boolean(state.telegramConfigured);
    failoverDot.classList.toggle("idle", !state.autoFailover);
    failoverLabel.textContent = t(state.autoFailover === null ? "autoHandoffUnknown"
      : state.autoFailover ? "autoHandoffOn" : "autoHandoffOff");
    telegramStatus.replaceChildren(
      h("span", null, tgKnown ? t(tgOn ? "telegramConnected" : "telegramNotConnected") : "Telegram"),
      h("span", {class: tgOn ? "rail-dot" : "rail-dot idle", "aria-hidden": "true"}));
  }

  function renderHealth() {
    state.connectionError = state.agentError || state.workError;
    connection.update(state.connectionError);
    if (state.agents !== displayedAgents || locale.lang !== displayedLanguage) {
      displayedAgents = state.agents;
      displayedLanguage = locale.lang;
      healthAgents.setAttribute("aria-label", t("agentStatus"));
      const agents = state.agents ?? [];
      const installed = agents.filter(agent => agent.state !== "missing");
      const visible = installed.length ? installed : agents.filter(agent => starterAgents.includes(agent.id));
      const pills = visible.map(agent => agentPill(agent, true));
      const labels = JSON.stringify(pills.map((badge, index) => [visible[index].id, badge.className, badge.textContent]));
      if (labels !== agentLabels) {
        agentLabels = labels;
        healthAgents.replaceChildren(...pills.map((badge, index) =>
          h("a", {class: "health-agent-link", href: agentLink(visible[index].id)}, badge)));
      }
    }
    const count = activeCount();
    const label = t(state.workError ? "connectionProblem" : workLoaded ? "activeJobs" : "loading", {count});
    if (label !== jobLabel) {
      jobLabel = label;
      const badge = pill(label, count ? "info" : "neutral");
      activeJobs.className = badge.className;
      activeJobs.replaceChildren(...badge.childNodes);
    }
    renderJobSummary();
  }

  async function refreshWork() {
    try {
      state.jobs = (await get("/api/work")).jobs;
      workLoaded = true;
      state.workError = null;
    } catch (problem) {
      if (problem.name !== "AbortError") state.workError = problem;
    }
    if (session.signal.aborted) return;
    renderHealth();
    if (["chat", "jobs", "agents"].includes(state.route)) state.view?.update?.(state);
  }

  function refreshHealth() {
    const project = agentsProject;
    return Promise.allSettled([
      get(project
        ? "/api/agents/status?" + new URLSearchParams({project_id: project})
        : "/api/agents/status").then(result => {
        if (session.signal.aborted) return;
        state.agentError = null;
        state.agents = result.agents;
        state.agentsScope = project;
        state.ollamaInstall = result.ollama_install;
        state.ollamaInstalled = result.ollama_installed;
        state.clockSkew = result.clock_skew_suspected;
        state.codexQuotaConflict = Boolean(result.codex_quota_conflict);
        state.codexQuotaSeatScopeUnverified = Boolean(result.codex_quota_seat_scope_unverified);
      }, problem => {
        if (!session.signal.aborted) state.agentError = problem;
      }).then(() => {
        if (session.signal.aborted) return;
        renderHealth();
        state.view?.update?.(state);
      }),
      get("/api/settings/runtime").catch(() => null).then(runtime => {
        if (session.signal.aborted) return;
        state.autoFailover = runtime?.auto_failover ?? null;
        renderRailStatus();
      }),
      !setupReady && route() !== "agents" && get("/api/setup/status").then(setup => {
        if (session.signal.aborted || route() === "agents" || setupDialog?.open) return;
        setupReady = setup.ready;
        const key = setupStateKey(setup);
        if (key === lastSetupKey) return;
        lastSetupKey = key;
        setupDialog = showSetup({refresh, toast}, setup);
      }),
      !telegramChecked && get("/api/telegram/status").then(tg => {
        if (session.signal.aborted) return;
        telegramChecked = true;
        state.telegramConfigured = Boolean(tg.configured);
        store.telegram = tg;
        renderRailStatus();
        state.view?.update?.(state);
      }),
    ]);
  }

  async function reopenSetup() {
    const signal = state.viewScope.signal;
    const setup = await get("/api/setup/status");
    if (!signal.aborted && !setupDialog?.open) {
      lastSetupKey = setupStateKey(setup);
      setupDialog = showSetup({refresh, toast}, setup, true);
    }
  }

  function refreshChats(force) {
    const workspace = store.chatWorkspace;
    const changed = chatWorkspace !== workspace;
    if (!changed && (chatTask || (!force && Date.now() < nextChatRefresh))) return chatTask;
    if (changed) {
      state.chats = [];
      state.chatHistoryError = null;
      chatWorkspace = workspace;
    }
    nextChatRefresh = Date.now() + 30000;
    const task = get("/api/chats" + chatQuery(workspace)).then(result => {
      if (chatTask !== task || session.signal.aborted) return;
      state.chats = result.chats;
      state.chatHistoryError = null;
    }, problem => {
      if (chatTask === task && !session.signal.aborted) state.chatHistoryError = problem;
    }).finally(() => {
      if (chatTask !== task) return;
      chatTask = null;
      if (session.signal.aborted) return;
      renderRailChats();
      if (state.route === "chat") state.view?.update?.(state);
    });
    chatTask = task;
    return task;
  }

  async function refresh(full = true) {
    if (session.signal.aborted) return {active: false};
    const project = state.route === "agents" ? store.projectId : "";
    if (full || project !== agentsProject || Date.now() >= nextSlowRefresh) {
      if (!slowTask) {
        agentsProject = project;
        nextSlowRefresh = Date.now() + 30000;
        slowTask = refreshHealth().finally(() => { slowTask = null; });
      }
    }
    const chats = refreshChats(full);
    healthTask ??= refreshWork().finally(() => { healthTask = null; });
    const view = state.view;
    const signal = state.viewScope.signal;
    const [active] = await Promise.all([
      view.refresh?.(state), healthTask, ...(full ? [slowTask, chats] : []),
    ]);
    if (signal.aborted) return {active: false};
    return {
      active: Boolean(active || activeCount()),
      revision: JSON.stringify([state.jobs.map(job => [job.id, job.status, job.updated_at]), view.revision?.()]),
    };
  }

  function lock() {
    if (lockTask) return lockTask;
    lockTask = authQueue.then(logout).then(() => {
      if (!session.signal.aborted) {
        returnToUnlock();
      }
    }).finally(() => { lockTask = null; });
    authQueue = lockTask.catch(() => {});
    return lockTask;
  }

  function preferences(values) {
    if (preferencesTask) return preferencesTask;
    preferencesTask = post("/api/ui/preferences", values).then(result => {
      if (session.signal.aborted) return;
      applyPreferences(result);
      renderControls();
      connection.element.querySelector("button").textContent = t("retry");
      mountRoute(true);
      void refresh();
    }).finally(() => { preferencesTask = null; });
    return preferencesTask;
  }

  function renderControls() {
    const toggle = languageToggle(lang => {
      for (const btn of toggle.querySelectorAll("button")) btn.disabled = true;
      void preferences({lang, mode: locale.mode}).catch(problem => {
        if (!session.signal.aborted) toast(problem.message, true);
      }).finally(() => {
        for (const btn of toggle.querySelectorAll("button")) btn.disabled = false;
      });
    });
    const lock = lockControl();
    controls.replaceChildren(
      h("a", {href: "#/jobs?status=active", class: "active-jobs-link"}, activeJobs),
      h("div", {class: "row desktop-controls"}, themeToggle(), toggle, lock), lockControl(true));
    renderHealth();
    renderRailStatus();
    renderRailChats();
  }

  function lockControl(mobile = false) {
    const lockButton = button([svgIcon("lock", mobile ? 18 : 15), !mobile && t("lock")], () => {
      lockButton.disabled = true;
      void lock().catch(problem => {
        if (!session.signal.aborted) toast(problem.message, true);
      }).finally(() => { lockButton.disabled = false; });
    }, {class: mobile ? "button ghost mobile-lock" : "button ghost compact",
      "aria-label": mobile ? t("lock") : null});
    return lockButton;
  }

  function mountRoute(force = false) {
    const name = route();
    if (name === "chat") {
      const id = routeParam("id");
      const workspace = routeParam("workspace") || "";
      if (!force && name === state.route) {
        if (store.chatId !== id || store.chatWorkspace !== workspace || routeParam("project")) {
          if (id) settleStartedChats([id]);
          store.chatWorkspace = workspace;
          state.view.selectChat(id);
        }
        return;
      }
      if (id) settleStartedChats([id]);
      store.chatId = id;
      store.chatWorkspace = workspace;
    } else if (!force && name === state.route) {
      state.view.locationChanged?.();
      return;
    }
    state.route = name;
    shell.dataset.route = name;
    sectionTitle.textContent = t(navLabels[name]);
    if (name === "chat") {
      sectionTitle.setAttribute("role", "heading");
      sectionTitle.setAttribute("aria-level", "1");
    } else {
      sectionTitle.removeAttribute("role");
      sectionTitle.removeAttribute("aria-level");
    }
    renderJobSummary();
    historyMenu.hidden = name !== "chat";
    historyMenu.open = false;
    historyLabel.textContent = t("recentChats");
    mobileSettings.setAttribute("aria-label", t("settings"));
    state.viewScope?.abort();
    closeDialogs();
    state.viewScope = new AbortController();
    nav.setAttribute("aria-label", t("navigation"));
    nav.replaceChildren(...routes.map(item => h("a", {
      class: item === "settings" ? "nav-settings" : null,
      href: item === "chat" && (store.chatId || store.chatWorkspace) ? "#/chat?" + new URLSearchParams({
        ...(store.chatId && {id: store.chatId}), ...(store.chatWorkspace && {workspace: store.chatWorkspace}),
      }) : "#/" + item, "aria-current": item === name ? "page" : null,
    }, svgIcon(navIcons[item], 18), h("span", null, t(navLabels[item])))));
    renderRailChats();
    stage.replaceChildren();
    state.view = views[name]({
      stage, preferences, lock, syncChats, themeToggle, reopenSetup, agents: () => state.agents, autoFailover: () => state.autoFailover,
      refresh, jobs: () => workLoaded && !state.workError ? state.jobs : null,
      setProjectJobSummary: summary => { projectJobSummary = summary; renderJobSummary(); },
      signal: state.viewScope.signal, sessionSignal: session.signal,
      toast: message => { if (!session.signal.aborted) toast(message); },
    });
    state.view.update?.(state);
    if (!state.view.locationChanged?.()) stage.focus();
  }

  Object.assign(state, {refresh, mountRoute, toast});
  renderControls();
  mountRoute();
  state.stopPolling = startPolling(() => refresh(false));
}

function handleLocation(restore = false) {
  const fragment = location.hash.slice(1);
  if (routes.includes(fragment.split(/[?#&]/, 1)[0])) {
    history.replaceState(history.state, "", "#/" + fragment);
  }
  const {access, pair} = consumeUnlockFragment();
  if (access) void authenticate(() => unlockKey(access));
  else if (pair) void authenticate(() => unlockPair(pair));
  else if (restore) void authenticate(restoreSession, true);
  if (panel) {
    panel.mountRoute();
    void panel.refresh(false);
  }
}

document.documentElement.dataset.theme = storedTheme();
applyPreferences(locale);
showUnlock();
onRelock(() => returnToUnlock(new Error(t("sessionExpired"))));
window.addEventListener("hashchange", () => handleLocation());
handleLocation(true);
