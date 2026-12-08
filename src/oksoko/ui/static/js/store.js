export const store = {
  drafts: new Map(),
  chatId: null,
  chatWorkspace: "",
  folder: "",
  projectId: "",
  telegram: null,
};

export const chatQuery = workspace => workspace ? "?workspace_id=" + encodeURIComponent(workspace) : "";

const terminal = new Set(["succeeded", "failed", "canceled", "cancelled"]);
const waiting = new Set(["awaiting_approval", "scheduled", "paused_quota", "blocked", "needs_review"]);
export const isActive = job => !terminal.has(job.status) && !waiting.has(job.status);
export const jobGroup = job => terminal.has(job.status) ? "done" : waiting.has(job.status) ? "waiting" : "active";

export function requestId() {
  return Array.from(crypto.getRandomValues(new Uint8Array(16)), byte => byte.toString(16).padStart(2, "0")).join("");
}

export function startPolling(refresh) {
  let stopped = false;
  let running = false;
  let timer;
  const pause = () => clearTimeout(timer);
  const visible = () => {
    pause();
    if (!document.hidden) void tick();
  };
  async function tick() {
    if (stopped || running || document.hidden) return;
    running = true;
    let active = false;
    try {
      active = await refresh();
    } finally {
      running = false;
      if (!stopped && !document.hidden) timer = setTimeout(tick, active ? 2500 : 15000);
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
