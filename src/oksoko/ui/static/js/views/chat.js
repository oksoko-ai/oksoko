import {get, post} from "../api.js";
import {button, copper, empty, errorBox, field, h, pill, promptCounter, run, showDialog, showError} from "../dom.js";
import {dateLabel, effortLabel, modelLabel, locale, percentLabel, reasonLabel, t} from "../i18n.js";
import {svgIcon} from "../icons.js";
import {routeParam} from "../router.js";
import {activeProjectSubmissions, chatQuery, isActive, markProjectSubmission, projectSubmissionUnconfirmed,
  projectSubmissionWasRefused, requestId, saveChatLocation, savePendingMessages, saveChatReceipts, settleStartedChats,
  store} from "../store.js";
import {agentLabel, supportsAutomaticChat} from "./agents.js";
import {chooseFolder} from "./projects.js";

const chatPath = id => "/api/chats/" + encodeURIComponent(id);
const workPath = id => "/api/work/" + encodeURIComponent(id);
const pendingMessages = store.pendingMessages;
const maxPrompt = 8000;
const maxPromptBytes = 16000;
const maxProjectPrompt = 2000;
const workModes = ["analysis", "auto", "council", "court", "tournament", "shadow", "autopilot"];
const composerLabels = {
  work: ["Work", "Çalış"],
  target: ["Target project", "Hedef proje"],
  noProject: ["No project", "Projesiz"],
  unavailableProject: ["Project unavailable", "Proje kullanılamıyor"],
  chooseProject: ["Choose a registered project.", "Kayıtlı bir proje seçin."],
  ask: ["Ask a question", "Soru sor"],
  inspect: ["Inspect project", "Projeyi incele"],
  write: ["Prepare changes", "Değişiklik hazırla"],
  joint: ["Joint reply", "Ortak yanıt"],
  chatScope: ["Chat only · No project files", "Yalnızca sohbet · Proje dosyaları okunmaz"],
  workScope: ["Read-only · Only an explicitly selected folder is inspected.", "Salt okunur · Yalnızca açıkça seçilen klasör incelenir."],
  jointScope: ["Joint reply · No project files", "Ortak yanıt · Proje dosyaları okunmaz"],
  inspectResult: ["SOLO · One read-only report", "SOLO · Tek salt okunur rapor"],
  teamResult: ["TEAM · Worker and coordinator calls · Review the delivery before applying", "TEAM · İşçi ve koordinatör çağrıları · Uygulamadan önce teslimatı inceleyin"],
  handoffOff: ["No automatic handoff", "Otomatik devir yok"],
  handoff: ["Handoff needs another eligible account with quota", "Devir için kotası olan başka bir uygun hesap gerekir"],
  jointResult: ["Several calls for one combined answer", "Tek ortak yanıt için birden çok çağrı"],
  isolated: ["Write in a separate copy", "Ayrı kopyada yazma"],
  confirmWrite: ["Allow writing in a separate copy", "Ayrı kopyada yazmaya izin ver"],
  projectReadOnly: ["Project submissions are unavailable in this session.", "Bu oturumda proje işi gönderilemez."],
  automaticAgent: ["Automatic agent selection", "Otomatik ajan seçimi"],
  noPaidFallback: ["Paid API fallback is off.", "Ücretli API’ye geçiş kapalı."],
  queued: ["Queued", "Sıraya alındı"],
  openJobs: ["Open All jobs", "Tüm işler’i aç"],
};
const copy = key => composerLabels[key][locale.lang === "tr" ? 1 : 0];
const inFlight = new Set();
const projectJobsLink = (project, id) => "#/jobs?" + new URLSearchParams({project, type: "task", ...(id && {id})});
const textExtensions = [".txt", ".md", ".csv", ".json", ".log"];
const imageTypes = {".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".webp": "image/webp"};
const modeLabel = mode => t("workMode_" + mode);
const canApprove = job => job.status === "awaiting_approval" && Boolean(job.approval?.digest)
  && Date.parse(job.run_at) > Date.now();

function scheduleTimes(value) {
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
  if (offset) return [date.toISOString()];
  const dayMs = 24 * 60 * 60_000;
  const offsets = new Set([date.getTimezoneOffset(),
    new Date(date.getTime() - dayMs).getTimezoneOffset(),
    new Date(date.getTime() + dayMs).getTimezoneOffset()]);
  return [...offsets].map(minutes => new Date(utc.getTime() + minutes * 60_000))
    .filter(candidate => candidate.getTime() - candidate.getTimezoneOffset() * 60_000 === utc.getTime())
    .sort((first, second) => first - second)
    .map(candidate => candidate.toISOString());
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

function missedSchedule(job) {
  return job.status === "awaiting_approval" && Date.parse(job.run_at) <= Date.now();
}

async function requestFingerprint(payload) {
  const digest = await crypto.subtle.digest("SHA-256", new TextEncoder().encode(JSON.stringify(payload)));
  return [...new Uint8Array(digest)].map(byte => byte.toString(16).padStart(2, "0")).join("");
}

function workSchedule(job) {
  if (!job.run_at) return null;
  return h("p", {class: "wrap"}, dateLabel(job.run_at), locale.mode === "expert" && [" · ", job.run_at],
    job.approval && [" · ", t("workScheduleRuns", {count: job.approval.runs}), " · ", t("readOnly")],
    missedSchedule(job) && h("span", {class: "schedule-note muted"}, t("workMissedSchedule")));
}

function localText(item, key = "message") {
  return item?.[locale.lang === "en" && item[key + "_en"] ? key + "_en" : key];
}

function workNotes(job) {
  return [localText(job.wait_reason), localText(job.review_summary, "notice")].filter(Boolean)
    .map(text => h("p", {class: "wrap muted"}, text));
}

function workProblem(job) {
  return job.recovery ? localText(job.recovery) : reasonLabel(job.error_detail || job.error);
}

function workCard(job, open, revise) {
  return h("article", {class: "card"}, h("div", {class: "row between"}, h("h3", null, job.title),
    pill(t(job.status), isActive(job) ? "info" : job.status === "succeeded" ? "ok" : job.status === "failed" ? "danger" : "warn")),
    h("p", {class: "muted"}, modeLabel(job.mode)), workSchedule(job), workNotes(job),
    job.steps?.length > 0 && h("ul", null, job.steps.map(step => h("li", null, step.label))),
    job.result && h("p", {class: "wrap"}, job.result),
    job.warnings?.map(warning => h("p", {class: "wrap error"}, warning)),
    (job.error_detail || job.error) && h("p", {class: "wrap error"}, workProblem(job)),
    h("div", {class: "row"}, button(t("workDetails"), () => open(false)),
      job.result && job.chat_id && button(t("askRevision"), () => revise(job)),
      job.status === "failed" && button(t("workWhyFailed"), () => open(true))));
}

function providerLabel(ctx, id, kind) {
  return agentLabel(ctx.agents?.()?.find(agent => agent.id === id) ?? {id, kind});
}

function agentFields(ctx, row) {
  return [
    (row.profile ?? row.provider) && providerLabel(ctx, row.profile ?? row.provider,
      row.profile !== row.provider ? row.provider : undefined),
    modelLabel(row), effortLabel(row),
    row.input_tokens == null && row.output_tokens == null && row.tokens != null && t("workTokens", {count: row.tokens}),
    row.input_tokens != null && row.input_tokens !== "unknown" && t("workInputTokens", {count: row.input_tokens}),
    row.cached_input_tokens != null && row.cached_input_tokens !== "unknown" &&
      t("workCachedInputTokens", {count: row.cached_input_tokens}),
    row.cache_read_input_tokens != null && row.cache_read_input_tokens !== "unknown" &&
      t("workCacheRead", {count: row.cache_read_input_tokens}),
    row.cache_creation_input_tokens != null && row.cache_creation_input_tokens !== "unknown" &&
      t("workCacheWrite", {count: row.cache_creation_input_tokens}),
    row.output_tokens != null && row.output_tokens !== "unknown" && t("workOutputTokens", {count: row.output_tokens}),
  ].filter(value => value && value !== "unknown").join(" · ") || t("unknown");
}

function quotaObservation(ctx, quota, label) {
  return h("div", {class: "stack tight"},
    h("p", {class: "wrap"}, [label, quota.profile && providerLabel(ctx, quota.profile), dateLabel(quota.observed_at)].filter(Boolean).join(" · ")),
    quota.windows.length ? h("ul", null, quota.windows.map(window => h("li", {class: "wrap"},
      [window.name || t("unknown"),
        window.remaining_pct == null ? t("quotaUnknown") : t("workQuotaRemaining", {percent: percentLabel(window.remaining_pct)}),
        window.reset_at && t("workQuotaReset", {time: dateLabel(window.reset_at)}),
        window.stale && t("workQuotaStale")].filter(Boolean).join(" · "))))
      : h("p", {class: "muted"}, t("quotaUnknown")));
}

function workAttribution(ctx, rows, job, showFailure = false) {
  const summaries = new Map(job.who_did_the_work?.map(row => [row.subtask, row]));
  for (const row of rows) {
    summaries.set(row.subtask, {...summaries.get(row.subtask), full: row});
  }
  const failed = [...summaries.values()].flatMap(row => (row.full ?? row).attempts ?? [])
    .filter(attemptFailed).at(-1);
  if (!summaries.size) {
    return job.metrics?.length ? h("ul", null, job.metrics.map(metric => h("li", {class: "wrap"},
      [metric.role, metric.stage, agentFields(ctx, metric)].join(" · ")))) : h("p", {class: "muted"}, t("noResults"));
  }
  return h("div", {class: "stack"}, [...summaries].map(([subtask, row]) => {
    const full = row.full ?? row;
    const reported = new Map(row.attempts?.map(attempt => [attempt.number, attempt]));
    return h("section", {class: "stack tight"},
      h("strong", null, subtask ? t("workSubtask", {count: subtask}) : t("workCoordinator"),
        row.status && " · " + t(row.status)),
      h("p", {class: "wrap"}, agentFields(ctx, {...row, ...full})),
      full.attempts.length === 0 && h("p", {class: "muted"}, t("workNoAttempts")),
      full.attempts.map(attempt => {
        const extra = reported.get(attempt.number);
        const heading = [t("workAttempt", {count: attempt.number}), attempt.status && t(attempt.status),
          attempt.retry && t("workRetry"), attempt.provider_switch && t("workProviderSwitch")];
        const reason = attempt.error_message || extra?.error_message || attempt.error_kind || extra?.error_kind;
        return h("details", {open: showFailure && attempt === failed},
          h("summary", null, heading.filter(Boolean).join(" · ")),
          reason && reason !== "none" && h("p", {class: "wrap error"}, reasonLabel(reason)),
          h("p", {class: "wrap"}, agentFields(ctx, {...extra, ...attempt,
            model: extra?.model !== "unknown" && extra?.model || attempt.model,
            effort: extra?.effort !== "unknown" && extra?.effort || attempt.effort})),
          extra?.account_quota_observations?.map(observation => quotaObservation(ctx, observation,
            t(observation.phase === "before" ? "workQuotaBefore" : "workQuotaAfter"))));
      }),
      full.account_quota?.map(quota => quotaObservation(ctx, quota, t("workCachedQuota"))));
  }));
}

function attemptFailed(attempt) {
  return ["failed", "not_started", "launch_uncertain"].includes(attempt.status)
    || Boolean(attempt.error_kind && !["none", "canceled"].includes(attempt.error_kind));
}

export function openWorkDetails(ctx, initialJob, showFailure = false) {
  const endpoint = workPath(initialJob.id);
  const version = job => JSON.stringify([
    job.status, job.updated_at, job.cancelable, job.review?.passed, job.share_state,
    canApprove(job), missedSchedule(job), job.error_detail, job.private_copy, job.older_copies,
  ]);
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
        const deleteCopy = route === "/cancel" && Boolean(job.deletes_folder_copy || job.private_copy);
        if (deleteCopy && job.deletes_folder_copy && !window.confirm(t("workCancelCopyConfirm"))) return;
        busy = true;
        controls.inert = preview.inert = true;
        void run(control, error, async () => {
          try {
            const data = await post(endpoint + route, deleteCopy ? {delete_copy: true} : body);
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
    function resumePreview({preview: step}) {
      if (!step?.can_resume) return load();
      preview.hidden = false;
      controls.hidden = true;
      preview.replaceChildren(h("h3", null, t("resume")), h("p", {class: "wrap"}, localText(step)),
        h("div", {class: "row"}, action("resume", "/resume", {confirm: true, digest: step.digest}),
          button(t("cancel"), () => { preview.hidden = true; controls.hidden = false; })));
      preview.querySelector("button").focus();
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
      job.cancelable && action(job.deletes_folder_copy ? "workCancelCopy" : job.private_copy ? "int_remove" : "cancel",
        "/cancel"),
      job.status === "paused_quota" && action("resume", "/resume"),
      job.recovery?.can_resume && action("resume", "/resume", {}, resumePreview),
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
    const attribution = Array.isArray(rows)
      ? workAttribution(ctx, rows, job, showFailure)
      : [rows instanceof Error && h("p", {class: "error"}, rows.message), workAttribution(ctx, [], job, showFailure)];
    content.replaceChildren(h("div", {class: "stack"},
      h("div", {class: "row between"}, h("h3", {class: "wrap"}, job.title), pill(t(job.status), job.status === "failed" ? "danger" : "neutral")),
      h("p", {class: "muted"}, modeLabel(job.mode),
        job.candidate_count && " · " + t("workCandidateCount", {count: job.candidate_count})),
      workSchedule(job), workNotes(job),
      job.folder && h("p", {class: "wrap"}, t("context"), " · ", job.folder),
      job.private_copy && h("p", {class: "wrap"},
        t(job.deletes_folder_copy && job.folder ? "workCopyKept" : "workCopyRetry"), " · ", job.private_copy),
      job.older_copies?.map(path => h("p", {class: "wrap"}, t("workCopyOlder"), " · ", path)),
      job.attachment && h("p", {class: "wrap"}, t("workAttachment"), " · ", job.attachment.name),
      h("details", null, h("summary", null, t("assignment")), h("p", {class: "wrap"}, job.text)),
      job.steps?.length > 0 && h("ul", null, job.steps.map(step => h("li", {class: "wrap"},
        step.label, " · ", t(step.status)))),
      job.result && h("p", {class: "wrap"}, job.result),
      job.warnings?.map(warning => h("p", {class: "wrap error"}, warning)),
      (job.error_detail || job.error) && h("p", {class: "wrap error"}, workProblem(job)),
      job.verification?.length > 0 && h("details", null, h("summary", null, t("workVerification")),
        h("ul", null, job.verification.map(check => h("li", {class: "wrap"}, check.label, " · ",
          t(check.passed == null ? "unverified" : check.passed ? "passed" : "failed"),
          check.detail && " · " + check.detail, check.evidence && " · " + check.evidence)))),
      verdict != null && h("p", null, t("workReview"), " · ", t(verdict ? "passed" : "failed")),
      job.share_state && h("p", null, t("telegram"), " · ", t("workShare_" + job.share_state)),
      h("details", {open: showFailure}, h("summary", null, t("attribution")), attribution),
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

function chatAvailabilityMessage(agents) {
  if (!agents) return "";
  const installed = agents.filter(agent => agent.state !== "missing");
  if (!installed.length) return t("chatNoAgentInstalled");
  const automatic = installed.filter(supportsAutomaticChat);
  if (automatic.some(agent => agent.routable && agent.enabled !== false)) return "";
  const enabled = automatic.filter(agent => agent.enabled !== false);
  if (enabled.length && enabled.every(agent => agent.authenticated === false || agent.reason === "sign_in_required")) {
    return t("chatNoAgentSignedIn");
  }
  const allowed = enabled.filter(agent => agent.allowed);
  if (!allowed.length) return t("chatNoAgentAllowed");
  if (allowed.every(agent => ["quota_exhausted", "quota_below_threshold", "quota_reserved"].includes(agent.reason))) {
    return t("chatNoAgentQuota");
  }
  return allowed.find(agent => agent.blockers?.length)?.blockers[0].text || t("chatNoAgentAvailable");
}

const chatAvailabilityErrors = {
  chat_no_service: "chatNoAgentAvailable",
  chat_login: "chatNoAgentSignedIn",
  chat_capacity: "chatNoAgentQuota",
};

export function mountChat(ctx) {
  const initialTarget = !store.chatId && !store.chatWorkspace && routeParam("project");
  if (initialTarget) {
    store.chatWorkspace = initialTarget;
    saveChatLocation();
  }
  let chats = [];
  let jobs = [];
  let chat = null;
  let sending = null;
  let projects = null;
  const revision = store.revisionProject && store.revisionProject === store.chatWorkspace && !store.chatId;
  delete store.revisionProject;
  let composerMode = revision ? "write" : "chat";
  let selection = 0;
  let historyWorkspace = store.chatWorkspace;
  let threadSignature;
  let threadRead = 0;
  let updateDetails;
  let assignmentDialog;
  let availability = "";
  let availabilityError;
  const availabilityText = h("p", {role: "status", class: "wrap"});
  const availabilityNotice = h("div", {class: "card row between", hidden: true},
    availabilityText, h("a", {class: "button", href: "#/agents"}, t("openAgents")));
  const error = errorBox();
  const historyError = errorBox();
  const threadError = errorBox();
  const workspaceError = errorBox();
  const thread = h("div", {class: "stack chat-thread"});
  const sendIcon = svgIcon("send", 18);
  const draftKey = () => store.chatId || (store.chatWorkspace ? "new-chat:" + store.chatWorkspace : null);
  const projectAction = () => composerMode === "inspect" || composerMode === "write";
  const selectedProject = () => projects?.find(project => project.id === store.chatWorkspace);
  const isBusy = () => inFlight.has(draftKey())
    || (projectAction() && activeProjectSubmissions.has(store.chatWorkspace));
  const editor = h("textarea", {
    rows: "2",
    placeholder: t("chatPlaceholder"),
    "aria-label": t("message"),
    "aria-describedby": "chat-prompt-count",
    oninput: () => {
      store.drafts.set(draftKey(), editor.value);
      writeApproval.checked = false;
      updateComposer();
    },
    onkeydown: event => {
      if (event.key === "Enter" && !event.isComposing &&
          (event.ctrlKey || event.metaKey || (!event.shiftKey && matchMedia("(pointer: fine)").matches))) {
        event.preventDefault();
        submitComposer();
      }
    },
  });
  const counter = h("p", {class: "muted work-prompt-count", id: "chat-prompt-count"});
  const send = copper(t("send"), null, {
    type: "submit",
    class: "button copper work-send",
    "aria-describedby": "work-authority",
  });
  const methods = [
    ["chat", copy("ask")], ["inspect", copy("inspect")], ["write", copy("write")],
    ["joint", copy("joint")], ["work", t("assignShort")],
  ].map(([mode, label]) => [mode, h("button", {
    type: "button",
    onclick: () => setMode(mode),
    "data-work-mode": mode,
  }, label)]);
  const modeSwitch = h("div", {class: "row segmented work-methods", role: "group", "aria-label": t("chooseAction")},
    methods.map(([, control]) => control));
  const workspace = h("select", {id: "work-project-target", onchange: () => {
    if (workspace.value === store.chatWorkspace) return;
    const nextMode = composerMode === "inspect" ? "inspect" : "chat";
    store.chatWorkspace = workspace.value;
    changeChat(null);
    setMode(nextMode);
  }});
  const authority = h("p", {class: "work-authority wrap", id: "work-authority"});
  const writeHint = h("p", {class: "muted work-write-hint wrap", hidden: true}, t("writeHint"));
  const writeApproval = h("input", {type: "checkbox", onchange: () => updateComposer()});
  const writeApprovalField = h("label", {class: "work-write-approval row", hidden: true}, writeApproval, copy("confirmWrite"));
  const projectNotice = h("div", {class: "work-project-notice wrap", role: "status", hidden: true});
  const projectProvider = h("select");
  const projectModel = h("input", {maxlength: 128});
  const projectEffort = h("input", {maxlength: 128});
  const projectPriority = h("select", null, ["normal", "low", "critical"].map(value =>
    h("option", {value}, t("priority_" + value))));
  const projectOptions = h("details", {hidden: true},
    h("summary", null, t("runOptions")), h("div", {class: "stack tight"},
      field(t("selectedProvider"), projectProvider), field(t("adapterField_model"), projectModel),
      field(t("runEffort"), projectEffort), field(t("runPriority"), projectPriority)));
  projectOptions.addEventListener("change", () => {
    writeApproval.checked = false;
    updateComposer();
  });
  const feedback = h("div", {class: "work-feedback wrap", role: "status", hidden: true});
  const form = h("form", {class: "card composer work-composer", onsubmit: event => {
    event.preventDefault();
    submitComposer();
  }},
  h("div", {class: "work-target chat-workspace"}, h("label", {for: workspace.id}, copy("target")), workspace),
  workspaceError, h("div", {class: "work-prompt"}, editor, counter),
  modeSwitch, projectOptions, authority, projectNotice, writeHint, writeApprovalField, error, feedback,
  h("div", {class: "composer-bar work-actions"}, send));

  const resume = button(t("setup"), () => void run(resume, error, ctx.reopenSetup));
  const mainCol = h("div", {class: "chat-main"},
    ctx.reopenSetup && resume, historyError, threadError, thread, availabilityNotice, form);
  ctx.stage.append(h("section", {class: "view work-view"}, mainCol));

  function setMode(next) {
    if (next === composerMode || isBusy()) return;
    composerMode = next;
    writeApproval.checked = false;
    showError(error, null);
    feedback.hidden = true;
    updateComposer();
  }

  function submitComposer() {
    updateComposer();
    if (isBusy() || (store.chatWorkspace && !selectedProject())) return;
    if (composerMode === "work") {
      if (!assignmentDialog?.open && editor.reportValidity()) assign();
      return;
    }
    if (send.disabled || !editor.reportValidity()) return;
    if (projectAction()) void submitProject();
    else if (composerMode === "joint") void submitJoint();
    else void sendChat();
  }

  function updateComposer() {
    const text = editor.value.trim();
    const used = [...text].length;
    const max = projectAction() ? maxProjectPrompt : maxPrompt;
    const limit = used > max ? t("charLimit")
      : !projectAction() && new TextEncoder().encode(text).length > maxPromptBytes ? t("charSizeLimit") : "";
    counter.textContent = t("charCount", {used, max}) + (limit ? " · " + limit : "");
    counter.classList.toggle("error", Boolean(limit));
    editor.setCustomValidity(limit);
    const project = selectedProject();
    const missing = Boolean(store.chatWorkspace && !project);
    const writing = composerMode === "write";
    const busy = isBusy();
    const uncertain = projectAction() && project && !busy && projectSubmissionUnconfirmed(project.id);
    const detail = missing ? (projects ? copy("unavailableProject") : t("loading"))
      : projectAction() && !project ? copy("chooseProject")
      : projectAction() && project?.writable === false ? copy("projectReadOnly")
      : uncertain ? t("projectSubmissionUncertain") : "";
    projectNotice.hidden = !detail;
    projectNotice.replaceChildren(h("span", null, detail));
    if (uncertain) {
      projectNotice.append(" ", h("a", {href: projectJobsLink(project.id)}, copy("openJobs")), " ",
        button(t("projectSubmissionRecover"), () => { markProjectSubmission(project.id, false); updateComposer(); }));
    }
    projectOptions.hidden = !projectAction() || !project;
    writeHint.hidden = writeApprovalField.hidden = !writing || !project || project.writable === false || Boolean(uncertain);
    writeApproval.disabled = busy;
    send.disabled = busy || Boolean(detail) || (composerMode !== "work" && !text)
      || Boolean(limit) || (writing && !writeApproval.checked);
    for (const [mode, control] of methods) {
      control.setAttribute("aria-pressed", String(mode === composerMode));
      control.disabled = busy;
    }
    const saved = pendingMessages.get(store.chatId);
    const newAttempt = saved?.failed && !saved.setupBlocked && saved.text === text;
    const label = busy ? t("sending") : composerMode === "chat" ? t(newAttempt ? "chatNewAttempt" : "send")
      : composerMode === "work" ? t("assignShort") : copy(composerMode);
    send.replaceChildren(composerMode === "chat" && !busy && !newAttempt ? sendIcon : "", label);
    const scope = composerMode === "chat" ? copy("chatScope") : composerMode === "joint" ? copy("jointScope")
      : composerMode === "work" ? copy("workScope") : writing ? copy("isolated") : t("readOnly");
    const calls = writing ? copy("teamResult") : composerMode === "inspect" ? copy("inspectResult")
      : composerMode === "joint" ? copy("jointResult") : "";
    const handoffOff = projectAction() ? project?.auto_failover === false || project?.providers?.length < 2
      : ctx.autoFailover?.() === false;
    authority.textContent = [scope, calls, copy(handoffOff ? "handoffOff" : "handoff"), (projectAction() && projectProvider.value) || copy("automaticAgent"),
      projectAction() && projectModel.value.trim(), projectAction() && projectEffort.value.trim(),
      copy("noPaidFallback")].filter(Boolean).join(" · ");
    const notice = availabilityError === "chat_no_service" ? availability || t("chatNoAgentAvailable")
      : availabilityError ? t(chatAvailabilityErrors[availabilityError]) : availability;
    availabilityNotice.hidden = composerMode !== "chat" || !notice;
    if (availabilityText.textContent !== notice) availabilityText.textContent = notice;
  }

  function updateTargets() {
    const value = store.chatWorkspace;
    workspace.replaceChildren(...[h("option", {value: ""}, copy("noProject")),
      ...(projects ?? []).map(project => h("option", {value: project.id}, project.name)),
      value && !selectedProject() && h("option", {value}, projects ? copy("unavailableProject") : t("loading"))].filter(Boolean));
    workspace.value = value;
    const providers = selectedProject()?.providers ?? [];
    projectProvider.replaceChildren(h("option", {value: ""}, t("automatic")),
      ...providers.map(id => h("option", {value: id}, providerLabel(ctx, id))));
  }

  function render() {
    ctx.syncChats?.(chats);
    if (updateDetails && !updateDetails(jobs)) updateDetails = null;
    const inlineJobs = jobs.filter(job => job.chat_id === store.chatId && (store.chatId || !store.chatWorkspace));
    const optimistic = sending?.visible() ? sending.text : "";
    const next = JSON.stringify([
      store.chatWorkspace, store.chatId, chat?.messages, inlineJobs, inlineJobs.some(missedSchedule), threadError.hidden, optimistic,
    ]);
    if (threadSignature === next) return;
    const nearBottom = !thread.lastElementChild ||
      thread.lastElementChild.getBoundingClientRect().bottom <=
        Math.min(window.innerHeight, form.getBoundingClientRect().top) + 120;
    threadSignature = next;
    const messages = chat?.messages ?? [];
    const message = (text, user) => h("article", {class: "message " + (user ? "user" : "assistant")},
      h("strong", null, user ? t("you") : "Oksoko"), h("p", {class: "wrap"}, text));
    const hasContent = messages.length > 0 || inlineJobs.length > 0 || optimistic;
    resume.hidden = Boolean(hasContent || store.chatId || store.chatWorkspace);
    const isLoading = Boolean(store.chatId && !chat && threadError.hidden);
    mainCol.classList.toggle("is-empty", !hasContent && !isLoading);
    thread.hidden = !hasContent && !isLoading;
    if (hasContent) {
      thread.replaceChildren(
        ...messages.map(item => message(item.text, item.role === "user")),
        ...inlineJobs.map(job => workCard(job, why => { updateDetails = openWorkDetails(ctx, job, why); }, item => {
          if (isBusy()) return;
          setMode("chat");
          if (!editor.value.trim()) {
            editor.value = t("askRevision") + " · " + item.title + " — ";
            store.drafts.set(draftKey(), editor.value);
            updateComposer();
          }
          editor.focus();
        })),
        ...(optimistic ? [message(optimistic, true), h("p", {class: "muted", role: "status"}, t("chatWorking"))] : []));
    } else if (isLoading) {
      thread.replaceChildren(empty(t("loading")));
    } else thread.replaceChildren();
    if (nearBottom && hasContent) thread.lastElementChild?.scrollIntoView({block: "nearest"});
  }

  function changeChat(id) {
    const target = !id && !routeParam("workspace") && routeParam("project");
    if (target) store.chatWorkspace = target;
    if (historyWorkspace !== store.chatWorkspace) {
      chats = [];
      historyWorkspace = store.chatWorkspace;
      showError(historyError, null);
    }
    selection++;
    if (assignmentDialog?.open) assignmentDialog.close();
    availabilityError = null;
    composerMode = "chat";
    projectOptions.open = false;
    projectModel.value = projectEffort.value = "";
    projectPriority.value = "normal";
    writeApproval.checked = false;
    feedback.hidden = true;
    store.chatId = id;
    saveChatLocation();
    chat = null;
    editor.value = store.drafts.get(draftKey()) || "";
    showError(error, null);
    showError(threadError, null);
    updateComposer();
    render();
    updateTargets();
    void ctx.refresh(false);
  }

  function update(state) {
    availability = chatAvailabilityMessage(state.agentError || state.agentsScope ? null : state.agents);
    updateComposer();
    if (Array.isArray(state.chats)) {
      chats = state.chats.filter(item => (item.workspace_id || "") === store.chatWorkspace);
      ctx.syncChats?.(chats);
    }
    if (state.chatHistoryError?.name !== "AbortError") showError(historyError, state.chatHistoryError);
    if (Array.isArray(state.jobs)) {
      jobs = state.jobs;
      render();
    }
  }

  async function refresh(state) {
    if (routeParam("project") && !routeParam("id") && !routeParam("workspace")) {
      changeChat(null);
      return;
    }
    if (state.jobs) jobs = state.jobs;
    if (Array.isArray(state.chats)) chats = state.chats.filter(item => (item.workspace_id || "") === store.chatWorkspace);
    const id = store.chatId;
    const owner = selection;
    const read = ++threadRead;
    const query = chatQuery(store.chatWorkspace);
    const results = await Promise.allSettled([
      projects ? null : get("/api/projects"),
      id ? get(chatPath(id) + query) : null,
    ]);
    if (ctx.signal.aborted || owner !== selection) return;
    const [projectResult, chatResult] = results;
    if (projectResult.value && !projects) {
      projects = projectResult.value.projects;
      updateTargets();
      showError(workspaceError, null);
    } else if (projectResult.status === "rejected" && projectResult.reason.name !== "AbortError") {
      showError(workspaceError, projectResult.reason);
    }
    if (read === threadRead && !inFlight.has(draftKey())) {
      if (chatResult.status === "fulfilled") {
        chat = chatResult.value?.chat ?? null;
        if (chat?.messages?.length) settleStartedChats([id]);
        showError(threadError, null);
      } else if (chatResult.reason.name !== "AbortError") {
        showError(threadError, chatResult.reason);
      }
    }
    updateComposer();
    render();
  }

  function sourceContext() {
    const owner = selection;
    const workspaceId = store.chatWorkspace;
    return {
      key: draftKey(), id: store.chatId,
      scope: workspaceId ? {workspace_id: workspaceId} : {},
      visible: () => !ctx.signal.aborted && owner === selection,
    };
  }

  function clearDraft(source, text) {
    if (store.drafts.get(source.key)?.trim() !== text) return;
    // A newly entered view of this draft may already be editing it.
    if (!source.visible() && draftKey() === source.key) return;
    store.drafts.delete(source.key);
    if (source.visible()) editor.value = "";
  }

  async function submitProject() {
    const source = sourceContext();
    const project = selectedProject();
    const prompt = editor.value.trim();
    const writing = composerMode === "write";
    if (activeProjectSubmissions.has(project.id) || projectSubmissionUnconfirmed(project.id)
        || (writing && !writeApproval.checked)) return;
    activeProjectSubmissions.add(project.id);
    markProjectSubmission(project.id, true);
    feedback.hidden = true;
    showError(error, null);
    updateComposer();
    try {
      const receipt = await post("/api/jobs", {project_id: project.id, prompt,
        scope: writing ? "workspace_write" : "read_only",
        ...(projectProvider.value && {provider: projectProvider.value}),
        ...(projectModel.value.trim() && {model: projectModel.value.trim()}),
        ...(projectEffort.value.trim() && {effort: projectEffort.value.trim()}),
        ...(projectPriority.value && projectPriority.value !== "normal" && {priority: projectPriority.value})});
      if (!receipt.id || receipt.status !== "queued") throw new Error(t("error"));
      markProjectSubmission(project.id, false);
      if (ctx.sessionSignal.aborted) return;
      clearDraft(source, prompt);
      if (source.visible()) {
        composerMode = "chat";
        projectOptions.open = false;
        projectProvider.value = projectModel.value = projectEffort.value = "";
        projectPriority.value = "normal";
        writeApproval.checked = false;
        feedback.replaceChildren(copy("queued"), " · ",
          h("a", {href: projectJobsLink(project.id, receipt.id)}, copy("openJobs")));
        feedback.hidden = false;
      }
    } catch (problem) {
      // These API responses reject the request before enqueueing. Treat transport,
      // gateway, timeout and malformed-success responses as potentially accepted.
      const refused = projectSubmissionWasRefused(problem);
      if (refused) markProjectSubmission(project.id, false);
      if (source.visible()) {
        writeApproval.checked = false;
        if ((!writing || refused) && problem.name !== "AbortError") showError(error, problem);
      }
    } finally {
      activeProjectSubmissions.delete(project.id);
      if (!ctx.signal.aborted) updateComposer();
    }
  }

  // An expired session returns to an empty composer. If the same first message is sent again,
  // continue the chat it already created so the server can recognize the request.
  // settleStartedChats() ends that.
  const interruptedChats = (scope) => Array.from(store.chatReceipts).filter(([id, receipt]) => receipt?.startsChat
    && !inFlight.has(id) && JSON.stringify(receipt.scope) === JSON.stringify(scope));

  async function sendChat() {
    const text = editor.value.trim();
    const source = sourceContext();
    if (!text || inFlight.has(source.key)) return;
    threadRead++;
    inFlight.add(source.key);
    availabilityError = null;
    updateComposer();
    showError(error, null);
    sending = {text, visible: source.visible};
    render();
    let id = source.id;
    let newId;
    let request;
    try {
      const digest = await requestFingerprint(text);
      if (ctx.sessionSignal.aborted) return;
      if (!id) {
        // Save the ID first. If the reply is lost, sending the message again repeats the same request:
        // it returns that chat, or creates it if the first request never arrived.
        newId = interruptedChats(source.scope).find(([, receipt]) => receipt.digest === digest)?.[0];
        if (!newId) {
          newId = requestId();
          store.chatReceipts.set(newId, {request_id: requestId(), digest, scope: source.scope, startsChat: true});
          saveChatReceipts();
        }
        const created = (await post("/api/chats", {...source.scope, chat_id: newId})).chat;
        id = created.id;
        inFlight.add(id);
        if (ctx.sessionSignal.aborted) return;
        // The first message of this chat arrived, also if another view is open now.
        if (created.messages?.length) settleStartedChats([id]);
        store.drafts.set(id, source.visible() ? editor.value : text);
        if (source.visible()) {
          store.drafts.delete(source.key);
          store.chatId = id;
          saveChatLocation();
          chat = created;
          render();
        }
      }
      const saved = pendingMessages.get(id);
      const receipt = store.chatReceipts.get(id);
      const receiptMatches = receipt?.digest === digest && JSON.stringify(receipt.scope) === JSON.stringify(source.scope);
      request = saved?.text === text && !saved.failed ? saved
        : receiptMatches ? {text, request_id: receipt.request_id} : {text, request_id: requestId()};
      pendingMessages.set(id, request);
      savePendingMessages();
      const startsChat = receiptMatches && receipt.startsChat;
      store.chatReceipts.set(id, {request_id: request.request_id, digest, scope: source.scope, ...(startsChat && {startsChat})});
      saveChatReceipts();
      const response = await post(chatPath(id) + "/messages", {text: request.text, request_id: request.request_id, ...source.scope});
      if (source.visible()) threadRead++;
      if (pendingMessages.get(id)?.request_id === request.request_id) {
        pendingMessages.delete(id);
        savePendingMessages();
      }
      if (store.chatReceipts.get(id)?.request_id === request.request_id) {
        store.chatReceipts.delete(id);
        saveChatReceipts();
      }
      if (store.drafts.get(id)?.trim() === text && (source.visible() || draftKey() !== id)) store.drafts.delete(id);
      if (source.visible()) {
        chat = response.chat;
        chats = [chat, ...chats.filter(item => item.id !== chat.id)];
        editor.value = store.drafts.get(id) || "";
      }
    } catch (problem) {
      if (!id && newId && problem.status !== 401 && projectSubmissionWasRefused(problem)) {
        store.chatReceipts.delete(newId);
        saveChatReceipts();
      }
      const setupBlocked = Object.hasOwn(chatAvailabilityErrors, problem.code);
      const retryAllowed = problem.retryable && (!problem.code || problem.code === "chat_attempt_failed" || setupBlocked);
      if (retryAllowed && request && store.chatReceipts.get(id)?.request_id === request.request_id) {
        store.chatReceipts.delete(id);
        saveChatReceipts();
      }
      if (!ctx.sessionSignal.aborted && retryAllowed && request) {
        pendingMessages.set(id, {...request, failed: true, setupBlocked});
        savePendingMessages();
      }
      if (problem.name !== "AbortError" && source.visible()) {
        if (setupBlocked) availabilityError = problem.code;
        else showError(error, problem);
      }
    } finally {
      inFlight.delete(source.key);
      if (id) inFlight.delete(id);
      if (sending?.visible === source.visible) sending = null;
      if (!ctx.signal.aborted) {
        updateComposer();
        render();
        void ctx.refresh(false);
      }
    }
  }

  async function sendWork(source, body) {
    const key = "work:" + JSON.stringify([source.id, source.scope]);
    const digest = await requestFingerprint(body);
    if (ctx.sessionSignal.aborted) return;
    const saved = store.chatReceipts.get(key);
    const request = saved?.digest === digest ? saved : {digest, request_id: requestId()};
    store.chatReceipts.set(key, request);
    saveChatReceipts();
    const settle = () => {
      if (store.chatReceipts.get(key) !== request) return;
      store.chatReceipts.delete(key);
      saveChatReceipts();
    };
    let job;
    try {
      ({job} = await post(source.id ? chatPath(source.id) + "/work" : "/api/work",
        {...body, request_id: request.request_id, ...source.scope}));
    } catch (problem) {
      // Reusing the ID of a refused request would repeat the same refusal. Keep it when the session expired.
      if (problem.status !== 401 && projectSubmissionWasRefused(problem)) settle();
      throw problem;
    }
    settle();
    if (ctx.sessionSignal.aborted) return;
    clearDraft(source, body.text);
    if (source.visible()) {
      ctx.toast(t(job.status));
      jobs = [job, ...jobs.filter(item => item.id !== job.id)];
      changeChat(job.chat_id);
    }
  }

  async function submitJoint() {
    const source = sourceContext();
    const text = editor.value.trim();
    inFlight.add(source.key);
    showError(error, null);
    updateComposer();
    try {
      await sendWork(source, {text, mode: "council"});
    } catch (problem) {
      if (source.visible() && problem.name !== "AbortError") showError(error, problem);
    } finally {
      inFlight.delete(source.key);
      if (!ctx.signal.aborted) updateComposer();
    }
  }

  function assign() {
    const source = sourceContext();
    const draft = h("textarea", {value: editor.value, required: true, oninput: () => {
      if (!source.visible()) return;
      store.drafts.set(source.key, draft.value);
      editor.value = draft.value;
      updateComposer();
    }});
    const {counter} = promptCounter(draft, "assign-prompt-count", maxPrompt, maxPromptBytes);
    let selectedFolder = store.chatWorkspace ? selectedProject()?.work_folder || "" : store.folder;
    const context = button(selectedFolder || t("addFolder"), () => chooseFolder(value => {
      if (!source.visible() || !dialog.open) return;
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
      updateOccurrences();
      modeHint.textContent = t("workModeHint_" + mode.value);
    }}, workModes.map(value => h("option", {value}, modeLabel(value))));
    const modeHint = h("p", {class: "muted"}, t("workModeHint_" + mode.value));
    const candidates = h("select", null, [2, 3, 4].map(value => h("option", {value}, value)));
    const candidatesField = field(t("workCandidates"), candidates);
    candidatesField.hidden = true;
    const schedule = h("input", {type: "datetime-local", oninput: updateOccurrences, onchange: updateOccurrences,
      "aria-describedby": "work-schedule-hint"});
    const occurrence = h("select");
    const occurrenceField = field(t("workScheduleOccurrence"), occurrence);
    occurrenceField.hidden = true;
    let occurrenceTime = "";
    function updateOccurrences() {
      let times = [];
      if (mode.value === "autopilot") {
        try {
          times = scheduleTimes(schedule.value);
        } catch {
          // Submission reports missing or invalid times.
        }
      }
      occurrenceField.hidden = times.length < 2;
      occurrence.required = times.length > 1;
      if (!occurrence.required) {
        occurrenceTime = "";
        return;
      }
      if (occurrenceTime === schedule.value) return;
      occurrenceTime = schedule.value;
      const format = Intl.DateTimeFormat(locale.lang, {hour: "numeric", minute: "numeric", timeZoneName: "shortOffset"});
      occurrence.replaceChildren(h("option", {value: ""}, t("workScheduleChooseOccurrence")),
        ...times.map((time, index) => h("option", {value: time},
          t(index === 0 ? "workScheduleFirst" : "workScheduleSecond", {time: format.format(new Date(time))}))));
      occurrence.value = "";
    }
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
    const submit = copper(t("assign"), null, {type: "submit"});
    const dialog = assignmentDialog = showDialog(t("assign"), h("form", {class: "stack", onsubmit: event => {
      event.preventDefault();
      void run(submit, note, async () => {
        const text = draft.value.trim();
        if (!text || !source.visible() || inFlight.has(source.key)) return;
        const body = {text, mode: mode.value};
        if (selectedFolder) body.folder = selectedFolder;
        if (body.mode === "tournament") body.candidate_count = Number(candidates.value);
        if (body.mode === "autopilot") {
          const times = scheduleTimes(schedule.value);
          updateOccurrences();
          if (times.length > 1 && !times.includes(occurrence.value)) {
            throw new Error(t("workScheduleChooseOccurrence"));
          }
          body.run_at = times.length > 1 ? occurrence.value : times[0];
        }
        const file = attachment.files?.[0];
        inFlight.add(source.key);
        updateComposer();
        try {
          if (file) body.attachment = await readAttachment(file);
          if (!dialog.open || !source.visible()) return;
          await sendWork(source, body);
          if (dialog.open) dialog.close();
        } finally {
          inFlight.delete(source.key);
          if (!ctx.signal.aborted) updateComposer();
        }
      });
    }}, field(t("assignment"), draft), counter, field(t("workMode"), mode), modeHint, candidatesField, scheduleField, scheduleHint, occurrenceField,
    h("div", {class: "row"}, context, clearFolder, pill(t("readOnly"))),
    h("p", {class: "muted"}, t("workReadOnlyHint")),
    field(t("workAttachment"), attachment),
    h("p", {class: "muted", id: "work-attachment-hint"}, t("workAttachmentHint")), clearAttachment, note, submit));
  }

  editor.value = store.drafts.get(draftKey()) || "";
  updateTargets();
  updateComposer();
  render();
  return {refresh, update, selectChat: changeChat, revision: () => threadSignature};
}
