import {consumeUnlockFragment, get, logout, onRelock, post, restoreSession, unlockKey, unlockPair} from "./api.js";
import {showSetup} from "./components/setup-modal.js";
import {button, copper, errorBox, field, h, pill, primary, showError} from "./dom.js";
import {applyPreferences, locale, t} from "./i18n.js";
import {svgIcon} from "./icons.js";
import {route, routes} from "./router.js";
import {chatQuery, isActive, startPolling, store} from "./store.js";
import {agentPill, mountAgents} from "./views/agents.js";
import {mountChat} from "./views/chat.js";
import {mountProjects} from "./views/projects.js";
import {mountSettings} from "./views/settings.js";

const app = document.getElementById("app");
const dialogs = document.getElementById("dialogs");
const toasts = document.getElementById("toasts");
const views = {chat: mountChat, projects: mountProjects, agents: mountAgents, settings: mountSettings};
const navIcons = {chat: "chat", projects: "folder", agents: "cpu", settings: "settings"};
const navLabels = {chat: "chat", projects: "navProjects", agents: "agents", settings: "settings"};
let panel;
let unlockScreen;
let unlockLanguage;
let authQueue = Promise.resolve();
let authPending = 0;

function toast(message, error = false) {
  const notice = h("p", {class: error ? "toast error" : "toast card"}, message);
  toasts.replaceChildren(notice);
  setTimeout(() => notice.remove(), 5000);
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
  const pair = h("input", {
    type: "text", class: "pair-input", required: true, maxlength: 9, placeholder: "ABCD-1234",
    autocapitalize: "characters", autocomplete: "one-time-code", spellcheck: "false",
    "aria-describedby": "pair-hint",
  });
  const key = h("input", {type: "password", required: true, autocomplete: "off"});
  const advanced = h("details", null, h("summary", null, t("advancedKey")));

  function form(input, label, unlock, accent = "copper") {
    const submit = accent === "copper"
      ? copper([svgIcon("lock", 16), t("unlock")], null, {type: "submit", class: "button copper unlock-submit"})
      : primary(t("unlock"), null, {type: "submit", class: "button primary unlock-submit"});
    return h("form", {class: "stack tight", onsubmit: event => {
      event.preventDefault();
      if (authPending) return;
      const value = input.value.trim();
      input.value = "";
      void authenticate(() => unlock(value));
    }}, field(t(label), input), submit);
  }

  const toggle = languageToggle(lang => {
    unlockLanguage = lang;
    applyPreferences({lang});
    showUnlock();
  });
  advanced.append(form(key, "accessKey", unlockKey, "primary"));
  // First-run local users just received an access-key file from `oksoko web`; remote origins stay pairing-first.
  if (window.location.hostname === "127.0.0.1" || window.location.hostname === "localhost") advanced.open = true;
  const card = h("section", {class: "card"},
    h("div", {class: "row between"},
      h("div", {class: "unlock-brand"}, svgIcon("logo", 32), h("h1", {class: "unlock-title"}, "Oksoko")),
      h("div", {class: "row"}, themeToggle(), toggle)),
    h("p", {class: "muted", id: "pair-hint"}, t("pairHint")),
    form(pair, "pairCode", unlockPair, "copper"),
    advanced, error);
  app.replaceChildren(h("main", {class: "unlock"}, card));
  unlockScreen = {error, forms: card.querySelectorAll("form")};
  showError(error, problem);
  setAuthBusy();
  if (!authPending) pair.focus();
}

function setAuthBusy() {
  for (const form of unlockScreen?.forms ?? []) {
    form.querySelector("button").disabled = authPending > 0;
  }
}

function authenticate(action, restoring = false) {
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
      if (problem.name !== "AbortError" && !(restoring && problem.status === 401)) {
        if (panel) toast(problem.message, true);
        else showError(unlockScreen.error, problem);
      }
    } finally {
      authPending--;
      setAuthBusy();
    }
  });
  return authQueue;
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
  store.drafts.clear();
  store.chatId = null;
  store.chatWorkspace = "";
  store.folder = "";
  store.projectId = "";
  store.telegram = null;
  showUnlock(problem);
}

function openPanel() {
  const session = new AbortController();
  const stage = h("main", {class: "stage", tabindex: "-1"});
  const state = {session, jobs: [], chats: [], agents: null, clockSkew: false, telegramConfigured: null, autoFailover: true};
  const nav = h("nav", {class: "nav"});
  const railChats = h("section", {class: "rail-chats", "aria-label": t("recentChats")});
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
  const health = h("header", {class: "health"}, healthAgents, controls);
  const rail = h("aside", {class: "rail"},
    h("div", {class: "brand"}, svgIcon("logo", 28), h("span", null, "Oksoko")),
    nav,
    railChats,
    railStatus);
  app.replaceChildren(h("div", {class: "shell"}, rail, health, stage));
  unlockScreen = null;
  panel = state;

  let healthTask;
  let preferencesTask;
  let lockTask;
  let setupChecked = false;
  let telegramChecked = false;
  let agentLabels;
  let jobLabel;
  let chatListSignature;
  let workLoaded = false;

  function activeCount() {
    return state.jobs.filter(isActive).length;
  }

  function openChat(id) {
    store.chatId = id;
    if (state.route !== "chat") {
      location.hash = "#/chat";
      return;
    }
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
        hidden: Boolean(store.chatWorkspace),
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
    renderRailChats();
  }

  function renderRailStatus() {
    const tgKnown = state.telegramConfigured !== null;
    const tgOn = Boolean(state.telegramConfigured);
    failoverDot.classList.toggle("idle", !state.autoFailover);
    failoverLabel.textContent = t(state.autoFailover ? "autoHandoffOn" : "autoHandoffOff");
    telegramStatus.replaceChildren(
      h("span", null, tgKnown ? t(tgOn ? "telegramConnected" : "telegramNotConnected") : "Telegram"),
      h("span", {class: tgOn ? "rail-dot" : "rail-dot idle", "aria-hidden": "true"}));
  }

  function renderHealth() {
    healthAgents.setAttribute("aria-label", t("agentStatus"));
    const agents = state.agents ?? [];
    const installed = agents.filter(agent => agent.state !== "missing");
    const visible = installed.length ? installed : agents.filter(agent => ["claude", "codex", "agy"].includes(agent.id));
    const pills = visible.map(agent => agentPill(agent, true));
    const labels = JSON.stringify(pills.map(item => [item.className, item.textContent]));
    if (labels !== agentLabels) {
      agentLabels = labels;
      healthAgents.replaceChildren(...pills);
    }
    const count = activeCount();
    const label = t(workLoaded ? "activeJobs" : "loading", {count});
    if (label !== jobLabel) {
      jobLabel = label;
      const badge = pill(label, count ? "info" : "neutral");
      activeJobs.className = badge.className;
      activeJobs.replaceChildren(...badge.childNodes);
    }
    renderRailStatus();
  }

  async function refreshHealth() {
    const workspace = store.chatWorkspace;
    const [agents, work, setup, tg, runtime, chatsRes] = await Promise.allSettled([
      get("/api/agents/status"),
      get("/api/work"),
      setupChecked ? null : get("/api/setup/status"),
      telegramChecked ? null : get("/api/telegram/status"),
      get("/api/settings/runtime").catch(() => null),
      get("/api/chats" + chatQuery(workspace)),
    ]);
    if (session.signal.aborted) return;
    state.autoFailover = Boolean(runtime.value?.auto_failover ?? true);
    if (agents.status === "fulfilled") {
      state.agents = agents.value.agents;
      state.ollamaInstall = agents.value.ollama_install;
      state.clockSkew = agents.value.clock_skew_suspected;
    }
    if (work.status === "fulfilled") {
      state.jobs = work.value.jobs;
      workLoaded = true;
    }
    if (!telegramChecked && tg.status === "fulfilled" && tg.value) {
      telegramChecked = true;
      state.telegramConfigured = Boolean(tg.value.configured);
      store.telegram = tg.value;
    }
    if (workspace === store.chatWorkspace) {
      if (chatsRes.status === "fulfilled") state.chats = chatsRes.value.chats;
      state.chatHistoryError = chatsRes.status === "rejected" ? chatsRes.reason : null;
    }
    renderHealth();
    renderRailChats();
    state.view?.update?.(state);
    if (!setupChecked && setup.status === "fulfilled" && setup.value) {
      setupChecked = true;
      showSetup(state, setup.value);
    }
  }

  function refresh() {
    if (session.signal.aborted) return Promise.resolve(false);
    healthTask ??= refreshHealth().finally(() => { healthTask = null; });
    const view = state.view;
    const signal = state.viewScope.signal;
    return healthTask.then(async () => {
      if (signal.aborted) return false;
      const active = await view.refresh?.(state);
      return Boolean(active || activeCount());
    });
  }

  function lock() {
    if (lockTask) return lockTask;
    lockTask = authQueue.then(logout).then(() => {
      if (!session.signal.aborted) returnToUnlock();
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
    const lockButton = button([svgIcon("lock", 15), t("lock")], () => {
      lockButton.disabled = true;
      void lock().catch(problem => {
        if (!session.signal.aborted) toast(problem.message, true);
      }).finally(() => { lockButton.disabled = false; });
    }, {class: "button ghost compact"});
    controls.replaceChildren(activeJobs, themeToggle(), toggle, lockButton);
    renderHealth();
    renderRailChats();
  }

  function mountRoute(force = false) {
    const name = route();
    if (!force && name === state.route) return;
    state.route = name;
    state.viewScope?.abort();
    closeDialogs();
    state.viewScope = new AbortController();
    nav.setAttribute("aria-label", t("navigation"));
    nav.replaceChildren(...routes.map(item => h("a", {
      href: "#/" + item, "aria-current": item === name ? "page" : null,
    }, svgIcon(navIcons[item], 18), h("span", null, t(navLabels[item])))));
    renderRailChats();
    stage.replaceChildren();
    state.view = views[name]({
      stage, preferences, lock, syncChats,
      refresh: () => healthTask ? healthTask.then(refresh) : refresh(),
      signal: state.viewScope.signal, sessionSignal: session.signal,
      toast: message => { if (!session.signal.aborted) toast(message); },
    });
    state.view.update?.(state);
    stage.focus();
  }

  Object.assign(state, {refresh, mountRoute, toast});
  renderControls();
  mountRoute();
  state.stopPolling = startPolling(refresh);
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
    void panel.refresh();
  }
}

document.documentElement.dataset.theme = storedTheme();
applyPreferences(locale);
showUnlock();
onRelock(() => returnToUnlock(new Error(t("sessionExpired"))));
window.addEventListener("hashchange", () => handleLocation());
handleLocation(true);
