import {get, post} from "../api.js";
import {button, copper, empty, errorBox, field, h, pill, primary, run, showDialog, showError} from "../dom.js";
import {dateLabel, locale, t} from "../i18n.js";
import {svgIcon} from "../icons.js";
import {chatQuery, isActive, requestId, store} from "../store.js";
import {chooseFolder} from "./projects.js";

const chatPath = id => "/api/chats/" + encodeURIComponent(id);
const workPath = id => "/api/work/" + encodeURIComponent(id);
const pendingMessages = new Map();
const workModes = ["analysis", "auto", "council", "court", "tournament", "shadow", "autopilot"];
const cancelable = new Set(["awaiting_approval", "scheduled", "queued", "running", "paused_quota"]);
const textExtensions = [".txt", ".md", ".csv", ".json", ".log"];
const imageTypes = {".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".webp": "image/webp"};
const modeLabel = mode => t("workMode_" + mode);
const canApprove = job => job.status === "awaiting_approval" && Boolean(job.approval?.digest)
  && Date.parse(job.run_at) > Date.now();

function scheduleTime(value) {
  const parts = /^(\d{4}-\d{2}-\d{2})[T ](\d{2}:\d{2})(?::(\d{2})(\.\d{1,6})?)?(Z|[+-]\d{2}:\d{2})?$/.exec(value.trim());
  if (!parts) throw new Error(t("workScheduleInvalid"));
  const [, day, minute, seconds = "00", fraction = "", offset = ""] = parts;
  const wallTime = day + "T" + minute + ":" + seconds;
  const milliseconds = fraction.slice(1, 4).padEnd(3, "0");
  const iso = wallTime + "." + milliseconds;
  const utc = new Date(iso + "Z");
  const date = new Date(iso + offset);
  if (!Number.isFinite(date.getTime()) || !Number.isFinite(utc.getTime())
      || !utc.toISOString().startsWith(wallTime)
      || (!offset && date.getTime() - date.getTimezoneOffset() * 60_000 !== utc.getTime())) {
    throw new Error(t("workScheduleInvalid"));
  }
  return date.toISOString();
}

async function readAttachment(file) {
  const name = file.name;
  const extension = name.slice(name.lastIndexOf(".")).toLowerCase();
  const mediaType = imageTypes[extension];
  if (name.startsWith(".") || /[/\\\x00-\x1f]/.test(name) || new TextEncoder().encode(name).length > 180
      || (!mediaType && !textExtensions.includes(extension))) {
    throw new Error(t("workAttachmentInvalid"));
  }
  if (file.size > (mediaType ? 2_000_000 : 20_000)) throw new Error(t("workAttachmentLimit"));
  if (!mediaType) {
    let text;
    try {
      text = new TextDecoder("utf-8", {fatal: true}).decode(await file.arrayBuffer());
    } catch {
      throw new Error(t("workAttachmentInvalid"));
    }
    if (!text.trim() || text.includes("\0")) throw new Error(t("workAttachmentInvalid"));
    return {name, text};
  }
  const data = await new Promise((resolve, reject) => {
    const reader = new FileReader();
    reader.onload = () => resolve(reader.result.split(",")[1]);
    reader.onerror = () => reject(new Error(t("workAttachmentInvalid")));
    reader.readAsDataURL(file);
  });
  return {name, media_type: mediaType, data};
}

function workSchedule(job) {
  if (!job.run_at) return null;
  return h("p", {class: "wrap"}, dateLabel(job.run_at), " · ", job.run_at,
    job.approval && [" · ", t("workScheduleRuns", {count: job.approval.runs}), " · ", t("readOnly")]);
}

function workCard(job, open) {
  return h("article", {class: "card"}, h("div", {class: "row between"}, h("h3", null, job.title),
    pill(t(job.status), isActive(job) ? "info" : job.status === "succeeded" ? "ok" : "warn")),
    h("p", {class: "muted"}, modeLabel(job.mode)), workSchedule(job),
    job.steps?.length > 0 && h("ul", null, job.steps.map(step => h("li", null, step.label))),
    job.result && h("p", {class: "wrap"}, job.result), job.error && h("p", {class: "wrap error"}, job.error),
    h("div", {class: "row"}, button(t("workDetails"), open)));
}

function agentFields(row) {
  return [
    row.profile ?? row.provider, row.model, row.effort,
    row.tokens != null && t("workTokens", {count: row.tokens}),
    row.input_tokens != null && row.input_tokens !== "unknown" && t("workInputTokens", {count: row.input_tokens}),
    row.output_tokens != null && row.output_tokens !== "unknown" && t("workOutputTokens", {count: row.output_tokens}),
  ].filter(value => value && value !== "unknown").join(" · ") || t("unknown");
}

function quotaObservation(quota, label) {
  return h("div", {class: "stack tight"},
    h("p", {class: "wrap"}, [label, quota.profile, dateLabel(quota.observed_at)].filter(Boolean).join(" · ")),
    quota.windows.length ? h("ul", null, quota.windows.map(window => h("li", {class: "wrap"},
      [window.name || t("unknown"),
        window.remaining_pct == null ? t("quotaUnknown") : t("workQuotaRemaining", {percent: window.remaining_pct}),
        window.reset_at && t("workQuotaReset", {time: dateLabel(window.reset_at)}),
        window.stale && t("workQuotaStale")].filter(Boolean).join(" · "))))
      : h("p", {class: "muted"}, t("quotaUnknown")));
}

function workAttribution(rows, job) {
  const summaries = new Map(job.who_did_the_work?.map(row => [row.subtask, row]));
  for (const row of rows) {
    summaries.set(row.subtask, {...summaries.get(row.subtask), full: row});
  }
  if (!summaries.size) {
    return job.metrics?.length ? h("ul", null, job.metrics.map(metric => h("li", {class: "wrap"},
      [metric.role, metric.stage, agentFields(metric)].join(" · ")))) : h("p", {class: "muted"}, t("noResults"));
  }
  return h("div", {class: "stack"}, [...summaries].map(([subtask, row]) => {
    const full = row.full ?? row;
    const reported = new Map(row.attempts?.map(attempt => [attempt.number, attempt]));
    return h("section", {class: "stack tight"},
      h("strong", null, subtask ? t("workSubtask", {count: subtask}) : t("workCoordinator"),
        row.status && " · " + t(row.status)),
      h("p", {class: "wrap"}, agentFields({...row, ...full})),
      full.attempts.length === 0 && h("p", {class: "muted"}, t("workNoAttempts")),
      full.attempts.map(attempt => {
        const extra = reported.get(attempt.number);
        const heading = [t("workAttempt", {count: attempt.number}), attempt.status && t(attempt.status),
          attempt.retry && t("workRetry"), attempt.provider_switch && t("workProviderSwitch")];
        return h("details", null, h("summary", null, heading.filter(Boolean).join(" · ")),
          h("p", {class: "wrap"}, agentFields({...extra, ...attempt,
            model: extra?.model !== "unknown" && extra?.model || attempt.model,
            effort: extra?.effort !== "unknown" && extra?.effort || attempt.effort})),
          extra?.account_quota_observations?.map(observation => quotaObservation(observation,
            t(observation.phase === "before" ? "workQuotaBefore" : "workQuotaAfter"))));
      }),
      full.account_quota?.map(quota => quotaObservation(quota, t("workCachedQuota"))));
  }));
}

function openWorkDetails(ctx, initialJob) {
  const endpoint = workPath(initialJob.id);
  const version = job => JSON.stringify([job.status, job.updated_at, job.review?.passed, job.share_state, canApprove(job)]);
  let latest = version(initialJob);
  let busy = false;
  let loading = false;
  const error = errorBox();
  const content = h("div", {class: "stack"}, h("p", {role: "status"}, t("loading")));
  const dialog = showDialog(t("workDetails"), h("div", {class: "stack"}, content, error));

  function render(job, rows) {
    const preview = h("section", {class: "stack tight card", hidden: true});
    const controls = h("div", {class: "row"});
    function action(label, route, body = {}, done = load) {
      const control = button(t(label), () => {
        if (busy || loading) return;
        busy = true;
        controls.inert = preview.inert = true;
        void run(control, error, async () => {
          try {
            const data = await post(endpoint + route, body);
            if (dialog.open) await done(data);
          } catch (problem) {
            if (dialog.open) await load();
            throw problem;
          } finally {
            if (route !== "/share" && !ctx.signal.aborted) void ctx.refresh();
          }
        }).finally(() => { busy = controls.inert = preview.inert = false; });
      });
      return control;
    }
    function sharePreview({share}) {
      preview.hidden = false;
      controls.hidden = true;
      preview.replaceChildren(h("h3", null, t("workSharePreview")),
        h("p", {class: "wrap"}, share.destination), h("pre", {class: "wrap"}, share.message),
        h("div", {class: "row"},
          action("workShareConfirm", "/share/confirm", {digest: share.digest}),
          button(t("cancel"), () => {
            preview.hidden = true;
            controls.hidden = false;
          })));
      preview.querySelector("button").focus();
    }
    const verdict = job.review?.passed;
    controls.append(...[
      cancelable.has(job.status) && action("cancel", "/cancel"),
      job.status === "paused_quota" && action("resume", "/resume"),
      canApprove(job) && action("workApproveSchedule", "/approve", {digest: job.approval.digest}),
      job.status === "succeeded" && job.review?.digest && verdict == null
        && button(t("workReview"), () => {
          preview.hidden = false;
          controls.hidden = true;
          preview.replaceChildren(h("h3", null, t("workReview")), h("div", {class: "row"},
            action("passed", "/review", {digest: job.review.digest, passed: true}),
            action("failed", "/review", {digest: job.review.digest, passed: false}),
            button(t("cancel"), () => { preview.hidden = true; controls.hidden = false; })));
          preview.querySelector("button").focus();
        }),
      job.status === "succeeded" && job.result && !job.share_state && action("workShare", "/share", {}, sharePreview),
    ].filter(Boolean));
    const attribution = rows instanceof Error
      ? [h("p", {class: "error"}, rows.message), workAttribution([], job)]
      : workAttribution(rows, job);
    content.replaceChildren(h("div", {class: "stack"},
      h("div", {class: "row between"}, h("h3", {class: "wrap"}, job.title), pill(t(job.status))),
      h("p", {class: "muted"}, modeLabel(job.mode),
        job.candidate_count && " · " + t("workCandidateCount", {count: job.candidate_count})),
      workSchedule(job),
      job.folder && h("p", {class: "wrap"}, t("context"), " · ", job.folder),
      job.attachment && h("p", {class: "wrap"}, t("workAttachment"), " · ", job.attachment.name),
      h("details", null, h("summary", null, t("assignment")), h("p", {class: "wrap"}, job.text)),
      job.steps?.length > 0 && h("ul", null, job.steps.map(step => h("li", {class: "wrap"},
        step.label, " · ", t(step.status)))),
      job.result && h("p", {class: "wrap"}, job.result),
      job.error && h("p", {class: "wrap error"}, job.error),
      job.verification?.length > 0 && h("details", null, h("summary", null, t("workVerification")),
        h("ul", null, job.verification.map(check => h("li", {class: "wrap"}, check.label, " · ",
          t(check.passed == null ? "unverified" : check.passed ? "passed" : "failed"),
          check.detail && " · " + check.detail, check.evidence && " · " + check.evidence)))),
      verdict != null && h("p", null, t("workReview"), " · ", t(verdict ? "passed" : "failed")),
      job.share_state && h("p", null, t("telegram"), " · ", t("workShare_" + job.share_state)),
      h("details", null, h("summary", null, t("attribution")), attribution),
      controls, preview));
  }

  async function load() {
    loading = true;
    try {
      const [{job}, attribution] = await Promise.all([
        get(endpoint), get(endpoint + "?include=attribution").catch(problem => problem),
      ]);
      if (dialog.open) {
        render(job, attribution.attribution ?? attribution);
        latest = version(job);
      }
    } catch (problem) {
      if (dialog.open && problem.name !== "AbortError") {
        showError(error, problem);
        content.replaceChildren(button(t("workRefreshDetails"), () => {
          showError(error, null);
          void load();
        }));
      }
    } finally {
      loading = false;
    }
  }
  void load();
  return jobs => {
    if (!dialog.open) return false;
    const listed = jobs.find(job => job.id === initialJob.id);
    if (!busy && !loading && listed && version(listed) !== latest) void load();
    return true;
  };
}

export function mountChat(ctx) {
  let chats = [];
  let jobs = [];
  let chat = null;
  let busy = false;
  let creating = false;
  let projectsLoaded = false;
  let composerMode = "chat";
  let selection = 0;
  let threadSignature;
  let updateDetails;
  const error = errorBox();
  const historyError = errorBox();
  const threadError = errorBox();
  const workspaceError = errorBox();
  const thread = h("div", {class: "stack chat-thread"});
  const editor = h("textarea", {
    maxlength: "8000",
    rows: "2",
    placeholder: t("chatPlaceholder"),
    "aria-label": t("message"),
    oninput: () => {
      store.drafts.set(store.chatId, editor.value);
      updateComposer();
    },
    onkeydown: event => {
      if (event.key === "Enter" && !event.shiftKey && !event.isComposing) {
        event.preventDefault();
        submitComposer();
      }
    },
  });
  const send = copper(svgIcon("send", 18), null, {
    type: "submit",
    class: "button copper send-circle",
    "aria-label": t("send"),
    title: t("send"),
  });
  const modeChatBtn = h("button", {
    type: "button",
    "aria-pressed": "true",
    onclick: () => setMode("chat"),
  }, t("chat"));
  const modeWorkBtn = h("button", {
    type: "button",
    "aria-pressed": "false",
    onclick: () => setMode("work"),
  }, t("assignShort"));
  const modeSwitch = h("div", {class: "segmented", role: "group", "aria-label": t("chooseAction")},
    modeChatBtn, modeWorkBtn);
  const folder = button("", () => selectFolder(), {class: "button compact"});
  const noFolder = button(t("noFolder"), () => { store.folder = ""; updateComposer(); }, {class: "button ghost compact"});
  const form = h("form", {class: "card composer", onsubmit: event => {
    event.preventDefault();
    submitComposer();
  }},
  editor,
  error,
  h("div", {class: "composer-bar"},
    h("div", {class: "row"}, folder, noFolder),
    h("div", {class: "row"}, modeSwitch, send)));

  const workspace = h("select", {onchange: () => {
    store.chatWorkspace = workspace.value;
    chats = [];
    showError(workspaceError, null);
    showError(historyError, null);
    changeChat(null);
  }}, h("option", {value: ""}, t("workProjectFreeChats")));
  const create = primary(t("newChat"), () => void createScopedChat(), {hidden: !store.chatWorkspace});
  const scopedNotice = h("p", {class: "muted", hidden: !store.chatWorkspace}, t("workScopedChatsHint"));
  const mainCol = h("div", {class: "chat-main"},
    h("div", {class: "stack tight"},
      h("div", {class: "row between chat-workspace"}, field(t("workChatWorkspace"), workspace), create),
      scopedNotice, workspaceError, historyError, threadError),
    thread, form);
  const mobileHistory = button(t("recentChats"), () => {
    let menu;
    menu = showDialog(t("recentChats"), historyList(() => menu.close()));
  }, {class: "button compact"});
  const mobileNew = button([svgIcon("plus", 15), t("newChat")], () => changeChat(null), {class: "button compact"});
  ctx.stage.append(h("section", {class: "view"},
    h("div", {class: "chat-mobile-bar"}, mobileHistory, mobileNew),
    mainCol));

  function setMode(next) {
    composerMode = next;
    modeChatBtn.setAttribute("aria-pressed", String(next === "chat"));
    modeWorkBtn.setAttribute("aria-pressed", String(next === "work"));
    updateComposer();
  }

  function submitComposer() {
    if (store.chatWorkspace || busy) return;
    if (composerMode === "work") {
      assign();
      return;
    }
    void sendChat();
  }

  function selectFolder() {
    chooseFolder(value => {
      store.folder = value;
      updateComposer();
    }, store.folder);
  }

  function updateComposer() {
    form.hidden = Boolean(store.chatWorkspace);
    mobileNew.hidden = form.hidden;
    create.hidden = scopedNotice.hidden = !store.chatWorkspace;
    create.disabled = creating;
    send.disabled = busy || (composerMode === "chat" && !editor.value.trim());
    send.setAttribute("aria-label", t(busy ? "sending" : composerMode === "work" ? "assign" : "send"));
    const folderLabel = store.folder ? store.folder.split("/").filter(Boolean).pop() || store.folder : t("addFolder");
    folder.replaceChildren(svgIcon(store.folder ? "folder" : "plus", 14), h("span", null, folderLabel));
    folder.title = store.folder || t("context");
    noFolder.hidden = !store.folder;
  }

  function historyList(afterSelect = () => {}) {
    const open = id => {
      afterSelect();
      changeChat(id);
    };
    return h("div", {class: "stack tight"},
      !store.chatWorkspace && button([svgIcon("plus", 15), t("newChat")], () => open(null)),
      chats.length ? chats.map(item => button(item.title, () => open(item.id),
        {"aria-pressed": String(item.id === store.chatId)})) : h("p", {class: "muted"}, t("noChats")));
  }

  function render() {
    ctx.syncChats?.(chats);
    if (updateDetails && !updateDetails(jobs)) updateDetails = null;
    const inlineJobs = jobs.filter(job => job.chat_id === store.chatId);
    const next = JSON.stringify([store.chatWorkspace, store.chatId, chat?.messages, inlineJobs, threadError.hidden]);
    if (threadSignature === next) return;
    threadSignature = next;
    const messages = chat?.messages ?? [];
    const hasContent = messages.length > 0 || inlineJobs.length > 0;
    const isLoading = Boolean(store.chatId && !chat && threadError.hidden);
    mainCol.classList.toggle("is-empty", !hasContent && !isLoading);
    if (hasContent) {
      thread.replaceChildren(
        ...messages.map(message => h("article", {class: "message " + (message.role === "user" ? "user" : "assistant")},
          h("strong", null, message.role === "user" ? t("you") : "Oksoko"), h("p", {class: "wrap"}, message.text))),
        ...inlineJobs.map(job => workCard(job, () => { updateDetails = openWorkDetails(ctx, job); })));
    } else if (isLoading) {
      thread.replaceChildren(empty(t("loading")));
    } else if (!store.chatWorkspace) {
      thread.replaceChildren(h("div", {class: "chat-hero"},
        h("div", {class: "chat-hero-mark", "aria-hidden": "true"}, svgIcon("logo", 26)),
        h("h2", null, t("chatGreeting")),
        h("p", null, t("newChatHint"))));
    } else thread.replaceChildren();
  }

  function changeChat(id) {
    selection++;
    store.chatId = id;
    chat = null;
    editor.value = store.drafts.get(id) || "";
    showError(error, null);
    showError(threadError, null);
    updateComposer();
    render();
    void ctx.refresh();
  }

  function update(state) {
    if (Array.isArray(state.chats)) {
      chats = state.chats;
      ctx.syncChats?.(chats);
    }
    if (state.chatHistoryError?.name !== "AbortError") showError(historyError, state.chatHistoryError);
    if (Array.isArray(state.jobs)) {
      jobs = state.jobs;
      render();
    }
  }

  async function refresh(state) {
    if (state.jobs) jobs = state.jobs;
    if (Array.isArray(state.chats)) chats = state.chats;
    const id = store.chatId;
    const owner = selection;
    const query = chatQuery(store.chatWorkspace);
    const results = await Promise.allSettled([
      projectsLoaded ? null : get("/api/projects"),
      id ? get(chatPath(id) + query) : null,
    ]);
    if (ctx.signal.aborted || owner !== selection) return;
    const [projectResult, chatResult] = results;
    if (projectResult.value && !projectsLoaded) {
      projectsLoaded = true;
      workspace.append(...projectResult.value.projects.map(project =>
        h("option", {value: project.id}, project.name, " · ", project.path)));
      workspace.value = store.chatWorkspace;
      showError(workspaceError, null);
    } else if (projectResult.status === "rejected" && projectResult.reason.name !== "AbortError") {
      showError(workspaceError, projectResult.reason);
    }
    if (!busy && !creating) {
      if (chatResult.status === "fulfilled") {
        chat = chatResult.value?.chat ?? null;
        showError(threadError, null);
      } else if (chatResult.reason.name !== "AbortError") {
        showError(threadError, chatResult.reason);
      }
    }
    render();
  }

  async function createScopedChat() {
    const workspaceId = store.chatWorkspace;
    if (!workspaceId || creating) return;
    const owner = selection;
    creating = true;
    updateComposer();
    showError(workspaceError, null);
    try {
      const {chat: created} = await post("/api/chats", {workspace_id: workspaceId});
      if (!ctx.signal.aborted && workspaceId === store.chatWorkspace) {
        chats = [created, ...chats.filter(item => item.id !== created.id)];
        if (owner === selection) changeChat(created.id);
        else render();
      }
    } catch (problem) {
      if (problem.name !== "AbortError" && !ctx.signal.aborted && owner === selection) showError(workspaceError, problem);
    } finally {
      creating = false;
      updateComposer();
    }
  }

  async function sendChat() {
    const text = editor.value.trim();
    if (!text || busy) return;
    busy = true;
    updateComposer();
    showError(error, null);
    const owner = selection;
    let id = store.chatId;
    try {
      if (!id) {
        const created = (await post("/api/chats")).chat;
        id = created.id;
        if (ctx.sessionSignal.aborted) return;
        store.drafts.set(id, store.drafts.get(null) ?? text);
        if (!ctx.signal.aborted && owner === selection) {
          store.drafts.delete(null);
          store.chatId = id;
          chat = created;
          render();
        }
      }
      const saved = pendingMessages.get(id);
      const request = saved?.text === text ? saved : {text, request_id: requestId()};
      pendingMessages.set(id, request);
      const response = await post(chatPath(id) + "/messages", request);
      pendingMessages.delete(id);
      if (store.drafts.get(id)?.trim() === text) store.drafts.delete(id);
      if (!ctx.signal.aborted && owner === selection) {
        chat = response.chat;
        editor.value = store.drafts.get(id) || "";
        render();
      }
    } catch (problem) {
      if (problem.retryable) pendingMessages.delete(id);
      if (problem.name !== "AbortError" && !ctx.signal.aborted && owner === selection) showError(error, problem);
    } finally {
      busy = false;
      updateComposer();
      if (!ctx.signal.aborted) void ctx.refresh();
    }
  }

  function assign() {
    const owner = selection;
    const sourceChat = store.chatId;
    const sourceDraft = editor.value;
    const draft = h("textarea", {value: sourceDraft, required: true, maxlength: "8000"});
    let selectedFolder = store.folder;
    const context = button(selectedFolder || t("addFolder"), () => chooseFolder(value => {
      selectedFolder = value;
      context.textContent = value;
      clearFolder.hidden = false;
    }, selectedFolder));
    const clearFolder = button(t("noFolder"), () => {
      selectedFolder = "";
      context.textContent = t("addFolder");
      clearFolder.hidden = true;
    }, {hidden: !selectedFolder});
    const mode = h("select", {value: "council", onchange: () => {
      candidatesField.hidden = mode.value !== "tournament";
      scheduleField.hidden = scheduleHint.hidden = mode.value !== "autopilot";
      schedule.required = mode.value === "autopilot";
    }}, workModes.map(value => h("option", {value}, modeLabel(value))));
    const candidates = h("select", null, [2, 3, 4].map(value => h("option", {value}, value)));
    const candidatesField = field(t("workCandidates"), candidates);
    candidatesField.hidden = true;
    const schedule = h("input", {type: "text", maxlength: "40", placeholder: "YYYY-MM-DD HH:MM",
      "aria-describedby": "work-schedule-hint"});
    const scheduleField = field(t("workSchedule"), schedule);
    const scheduleHint = h("p", {class: "muted", id: "work-schedule-hint", hidden: true},
      t("workScheduleHint", {zone: Intl.DateTimeFormat(locale.lang).resolvedOptions().timeZone}));
    scheduleField.hidden = true;
    const attachment = h("input", {type: "file", accept: [...textExtensions, ...Object.keys(imageTypes)].join(","),
      "aria-describedby": "work-attachment-hint",
      onchange: () => { clearAttachment.hidden = !attachment.files.length; }});
    const clearAttachment = button(t("workClearAttachment"), () => {
      attachment.value = "";
      clearAttachment.hidden = true;
    }, {hidden: true});
    const note = errorBox();
    let signature = "";
    let id;
    const submit = copper(t("assign"), null, {type: "submit"});
    const dialog = showDialog(t("assign"), h("form", {class: "stack", onsubmit: event => {
      event.preventDefault();
      void run(submit, note, async () => {
        const text = draft.value.trim();
        if (!text) return;
        const body = {text, mode: mode.value};
        if (selectedFolder) body.folder = selectedFolder;
        if (body.mode === "tournament") body.candidate_count = Number(candidates.value);
        if (body.mode === "autopilot") body.run_at = scheduleTime(schedule.value);
        const file = attachment.files[0];
        if (file) body.attachment = await readAttachment(file);
        if (!dialog.open || ctx.signal.aborted) return;
        const next = JSON.stringify(body);
        if (next !== signature) {
          signature = next;
          id = requestId();
        }
        const {job} = await post(sourceChat ? chatPath(sourceChat) + "/work" : "/api/work",
          {...body, request_id: id});
        if (ctx.sessionSignal.aborted) return;
        if (store.drafts.get(sourceChat) === sourceDraft) store.drafts.delete(sourceChat);
        dialog.close();
        ctx.toast(t(job.status));
        jobs = [job, ...jobs.filter(item => item.id !== job.id)];
        if (!ctx.signal.aborted && owner === selection) {
          setMode("chat");
          changeChat(job.chat_id);
        } else if (!ctx.signal.aborted) {
          void ctx.refresh();
        }
      });
    }}, field(t("assignment"), draft), field(t("workMode"), mode), candidatesField, scheduleField, scheduleHint,
    h("div", {class: "row"}, context, clearFolder, pill(t("readOnly"))),
    field(t("workAttachment"), attachment),
    h("p", {class: "muted", id: "work-attachment-hint"}, t("workAttachmentHint")), clearAttachment, note, submit));
  }

  editor.value = store.drafts.get(store.chatId) || "";
  updateComposer();
  render();
  return {refresh, update, selectChat: changeChat};
}
