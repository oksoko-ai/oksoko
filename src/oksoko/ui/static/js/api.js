import {locale, t} from "./i18n.js";
import {route} from "./router.js";

let csrf = "";
let session = new AbortController();
const invalidated = new EventTarget();

export function onRelock(listener) {
  invalidated.addEventListener("relock", listener);
}

function endSession(notify) {
  session.abort();
  session = new AbortController();
  csrf = "";
  if (notify) invalidated.dispatchEvent(new Event("relock"));
}

async function request(path, {method = "GET", body, key, probe = false, onProgress} = {}) {
  const owner = session;
  const headers = {"Accept-Language": locale.lang, "X-Oksoko-UI-Mode": locale.mode};
  if (body !== undefined) headers["Content-Type"] = "application/json";
  if (key) headers.Authorization = "Bearer " + key;
  if (method !== "GET" && csrf) headers["X-Oksoko-CSRF"] = csrf;
  if (onProgress) headers.Accept = "application/x-ndjson";

  const timeout = onProgress ? null : new AbortController();
  const cancel = () => timeout?.abort(owner.signal.reason);
  owner.signal.addEventListener("abort", cancel, {once: true});
  const timer = timeout && setTimeout(() => timeout.abort(), 120000);
  try {
    const response = await fetch(path, {
      method, headers, credentials: "same-origin", redirect: "error",
      body: body === undefined ? undefined : JSON.stringify(body), signal: timeout?.signal ?? owner.signal,
    });
    if (response.ok && onProgress) return readDemoStream(response, onProgress);
    const payload = await response.json().catch(problem => {
      if (problem.name === "SyntaxError" && !response.ok) return {};
      throw problem;
    }) ?? {};
    owner.signal.throwIfAborted();
    if (!response.ok) {
      if (response.status === 401 && !probe) endSession(true);
      const gateway = [502, 503, 504].includes(response.status);
      const error = new Error(payload.error || t(gateway ? "connectionLost" : "error"));
      error.status = response.status;
      error.code = payload.code;
      error.retryable = payload.retryable === true;
      if (response.status === 503 && payload.code === "busy") {
        error.retryAfter = Number(response.headers.get("Retry-After")) || 2;
        error.retryAt = Date.now() + error.retryAfter * 1000;
      }
      throw error;
    }
    return payload;
  } catch (problem) {
    if (timeout?.signal.aborted && !owner.signal.aborted) throw new Error(t("requestTimeout"));
    if (problem instanceof TypeError) throw new Error(t("connectionLost"));
    if (problem instanceof SyntaxError) throw new Error(t("error"));
    throw problem;
  } finally {
    clearTimeout(timer);
    owner.signal.removeEventListener("abort", cancel);
  }
}

async function readDemoStream(response, onProgress) {
  const reader = response.body.pipeThrough(new TextDecoderStream()).getReader();
  let pending = "";
  let result;
  try {
    while (true) {
      const {value, done} = await reader.read();
      if (done) break;
      const lines = (pending + value).split("\n");
      pending = lines.pop();
      for (const line of lines) {
        const item = JSON.parse(line);
        if (item.type === "error") throw new Error(item.error);
        if (item.type === "progress") onProgress(item);
        if (item.type === "result") result = item;
      }
    }
  } finally {
    reader.releaseLock();
  }
  if (!result) throw new Error(t("error"));
  return result;
}

export const get = path => request(path);
export const post = (path, body = {}) => request(path, {method: "POST", body});
export const remove = (path, body) => request(path, {method: "DELETE", body});
export const tryDemo = (onProgress, apply = false) => request("/api/demo/try", {
  method: "POST", body: apply ? {apply: true} : {}, onProgress,
});

export async function restoreSession() {
  csrf = (await request("/api/auth/session", {probe: true})).csrf_token;
}

export async function unlockKey(key) {
  const result = await request("/api/auth/session", {method: "POST", body: {}, key, probe: true});
  csrf = result.csrf_token;
}

export async function unlockPair(input) {
  const raw = input.replace(/[\s-]/g, "").toUpperCase();
  if (!/^[A-Z0-9]{8}$/.test(raw)) throw new Error(t("pairHint"));
  const code = raw.slice(0, 4) + "-" + raw.slice(4);
  const result = await request("/api/access/pair", {method: "POST", body: {code, session: true}, probe: true});
  csrf = result.csrf_token;
}

export async function logout() {
  await request("/api/auth/logout", {method: "POST", body: {}, probe: true}).catch(error => {
    if (error.status !== 401) throw error;
  });
  endSession(false);
}

export function consumeUnlockFragment() {
  const [name, ...fragments] = location.hash.slice(1).split(/[?#&]/);
  const fields = new URLSearchParams((name.startsWith("/") ? fragments : [name, ...fragments]).join("&"));
  const access = fields.get("access");
  const pair = fields.get("pair");
  if (fields.has("access") || fields.has("pair")) {
    fields.delete("access");
    fields.delete("pair");
    const query = fields.size ? "?" + fields : "";
    history.replaceState(null, "", location.pathname + location.search + "#/" + route() + query);
  }
  return {access, pair};
}
