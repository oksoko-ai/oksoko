import {route, routeParam} from "./router.js";

function readSession(key, fallback) {
  try {
    return JSON.parse(sessionStorage.getItem("oksoko." + key)) ?? fallback;
  } catch {
    return fallback;
  }
}

function saveSession(key, value) {
  try {
    sessionStorage.setItem("oksoko." + key, JSON.stringify(value));
  } catch {
    // In-memory state still works when browser storage is disabled.
  }
}

function sessionEntries(key) {
  const entries = readSession(key, []);
  return Array.isArray(entries) ? entries.filter(entry => Array.isArray(entry) && entry.length === 2) : [];
}

class Drafts extends Map {
  constructor() {
    super();
    for (const [id, text] of sessionEntries("drafts")) super.set(id, text);
  }

  set(id, text) {
    super.set(id, text);
    saveSession("drafts", [...this]);
    return this;
  }

  delete(id) {
    const removed = super.delete(id);
    if (removed) saveSession("drafts", [...this]);
    return removed;
  }

  clear() {
    super.clear();
    saveSession("drafts", []);
  }
}

let projectId = readSession("project", "");
export const store = {
  drafts: new Drafts(),
  pendingMessages: new Map(sessionEntries("pendingMessages")),
  // Request IDs survive relock without preserving the prompt. Values contain only
  // a digest and scope so an identical retry can reuse the server idempotency key.
  chatReceipts: new Map(sessionEntries("chatReceipts")),
  chatId: route() === "chat" ? routeParam("id") : null,
  chatWorkspace: route() === "chat" ? routeParam("workspace") || "" : "",
  folder: "",
  get projectId() { return projectId; },
  set projectId(value) {
    projectId = value;
    saveSession("project", value);
  },
  telegram: null,
};

export function saveChatLocation() {
  const query = new URLSearchParams();
  if (store.chatId) query.set("id", store.chatId);
  if (store.chatWorkspace) query.set("workspace", store.chatWorkspace);
  const hash = "#/chat" + (query.size ? "?" + query : "");
  if (route() === "chat") history.replaceState(history.state, "", hash);
  else location.hash = hash;
}

export function savePendingMessages() {
  saveSession("pendingMessages", [...store.pendingMessages]);
}

export function saveChatReceipts() {
  saveSession("chatReceipts", [...store.chatReceipts]);
}

// The first message of an interrupted chat can be sent again from an empty composer. That ends
// when the owner sees the chat or, without IDs, asks for a new one in the selected workspace.
export function settleStartedChats(ids) {
  const started = [...store.chatReceipts].filter(([id, receipt]) => receipt?.startsChat && (ids ? ids.includes(id)
    : (receipt.scope?.workspace_id || "") === (store.chatWorkspace || ""))).map(([id]) => id);
  for (const id of started) {
    const {startsChat, ...receipt} = store.chatReceipts.get(id);
    store.chatReceipts.set(id, receipt);
  }
  if (started.length) saveChatReceipts();
}

export const chatQuery = workspace => workspace ? "?workspace_id=" + encodeURIComponent(workspace) : "";

const terminal = new Set(["succeeded", "failed", "canceled", "cancelled", "interrupted", "timed_out"]);
const waiting = new Set(["awaiting_approval", "scheduled", "paused_quota", "blocked", "needs_review"]);
export const isActive = job => !terminal.has(job.status) && !waiting.has(job.status);
export const jobGroup = job => job.status === "failed" ? "failed" : terminal.has(job.status) ? "done" : waiting.has(job.status) ? "waiting" : "active";

export function requestId() {
  return Array.from(crypto.getRandomValues(new Uint8Array(16)), byte => byte.toString(16).padStart(2, "0")).join("");
}

export function startPolling(refresh) {
  let stopped = false;
  let running = false;
  let timer;
  let revision;
  let changedAt = Date.now();
  const pause = () => clearTimeout(timer);
  const visible = () => {
    pause();
    if (!document.hidden) void tick();
  };
  async function tick() {
    if (stopped || running || document.hidden) return;
    running = true;
    let interval = 15000;
    try {
      const result = await refresh();
      if (result.revision !== revision) {
        revision = result.revision;
        changedAt = Date.now();
      }
      if (result.active) interval = Date.now() - changedAt < 120000 ? 2500 : 10000;
    } finally {
      running = false;
      if (!stopped && !document.hidden) timer = setTimeout(tick, interval);
    }
  }
  document.addEventListener("visibilitychange", visible);
  void tick();
  return () => {
    stopped = true;
    pause();
    document.removeEventListener("visibilitychange", visible);
  };
}

export const activeProjectSubmissions = new Set();
const unconfirmedProjectSubmissions = new Set();
const projectSubmissionKey = id => "oksoko.writeUnconfirmed." + id;

export function projectSubmissionUnconfirmed(id) {
  try {
    return unconfirmedProjectSubmissions.has(id) || sessionStorage.getItem(projectSubmissionKey(id)) === "1";
  } catch {
    return unconfirmedProjectSubmissions.has(id);
  }
}

export function markProjectSubmission(id, pending) {
  if (pending) unconfirmedProjectSubmissions.add(id);
  else unconfirmedProjectSubmissions.delete(id);
  try {
    if (pending) sessionStorage.setItem(projectSubmissionKey(id), "1");
    else sessionStorage.removeItem(projectSubmissionKey(id));
  } catch {
    // Keep the same in-memory guard across navigation.
  }
}

export function projectSubmissionWasRefused(problem) {
  // A busy chat database answered before the request was read, or the server found an earlier copy that it cannot
  // check now. The request may have arrived either way.
  if (problem.code === "chat_busy" || problem.code === "work_request_unconfirmed") return false;
  return [400, 401, 403, 404, 409, 413, 422].includes(problem.status)
    || (problem.status === 503 && problem.code === "error.queue_full");
}
