import {get, post} from "../api.js";
import {button, empty, errorBox, field, h, pill, primary, run, showDialog, showError} from "../dom.js";
import {dateLabel, locale, t} from "../i18n.js";
import {jobGroup, store} from "../store.js";

const types = ["development", "research", "social_media", "general_chat"];
const pathFor = id => "/api/projects/" + encodeURIComponent(id);
const labels = {
  task: ["Task", "Görev"], event: ["Event", "Olay"], attempt: ["Attempt", "Deneme"], checkpoint: ["Checkpoint", "Kontrol noktası"],
};

export function chooseFolder(onChoose, initial = "") {
  let parent = initial;
  let loading = false;
  const error = errorBox();
  const folders = h("div", {class: "stack tight folder-list"});
  const location = h("p", {class: "wrap muted"});
  const up = button(t("upFolder"), () => void browse(parent.split("/").slice(0, -1).join("/")));
  const use = primary(t("useFolder"), () => {
    if (loading || !parent) return;
    dialog.close();
    onChoose(parent);
  });
  const dialog = showDialog(t("chooseFolder"), h("div", {class: "stack"}, location,
    h("div", {class: "row"}, up, use), folders, error));
  async function browse(value) {
    if (loading) return;
    loading = true;
    folders.inert = true;
    up.disabled = use.disabled = true;
    showError(error, null);
    try {
      const data = await get("/api/work/folders?parent=" + encodeURIComponent(value));
      if (!dialog.open) return;
      parent = data.parent;
      location.textContent = parent || t("rootFolder");
      folders.replaceChildren(...(data.folders.length ? data.folders.map(item =>
        h("div", {class: "row folder-line"},
          button("▸ " + item.name, () => void browse(item.path), {"aria-label": t("openFolder", {name: item.name})}),
          button(t("chooseFolder"), () => {
            dialog.close();
            onChoose(item.path);
          }))) : [h("p", {class: "muted wrap"}, data.missing_root
          ? t("missingProjectRoot", {path: data.missing_root})
          : t("noResults"))]));
    } catch (problem) {
      if (problem.name !== "AbortError") showError(error, problem);
    } finally {
      loading = folders.inert = false;
      up.disabled = use.disabled = !parent;
    }
  }
  void browse(initial);
}

export function reviewRouting(ctx, plan, onComplete = () => {}) {
  const changes = plan.changes;
  const error = errorBox();
  const waiting = h("p", {class: "muted wrap", role: "status", hidden: true}, t("planApplying"));
  const submit = primary(t("approve"), () => void run(submit, error, async () => {
    waiting.hidden = false;
    const {result} = await post("/api/onboarding/complete", {plan: plan.request, digest: plan.digest, approved: true})
      .finally(() => { waiting.hidden = true; });
    dialog.close();
    onComplete(result);
    ctx.toast(t("saved"));
    await ctx.refresh();
  }), {disabled: Boolean(plan.blockers.length)});
  const list = h("ul", null, plan.blockers.map(item => h("li", null, item.provider)));
  const dialog = showDialog(t("reviewPlan"), h("div", {class: "stack"},
    plan.workspace && h("p", {class: "wrap"}, plan.workspace.folder),
    h("div", {class: "stack tight"}, h("strong", null, t("providers")),
      h("p", {class: "wrap"}, changes.allowed_providers.before.join(", "), " → ", changes.allowed_providers.after.join(", ")),
      h("strong", null, t("policy")), h("p", null, changes.routing_policy.before, " → ", changes.routing_policy.after)),
    plan.blockers.length > 0 && h("div", {class: "stack tight"}, h("p", null, t("blockedPlan")), list), waiting, error, submit));
}

function addProject(ctx, hasProjects) {
  chooseFolder(folder => {
    const type = h("select", null, types.map(value => h("option", {value}, t(value))));
    const error = errorBox();
    const submit = primary(t(hasProjects ? "reviewPlan" : "save"), () => void run(submit, error, async () => {
      const workspace = {folder, workspace_type: type.value};
      if (!hasProjects) {
        const result = await post("/api/setup/workspace", workspace);
        store.projectId = result.workspace.id;
        dialog.close();
        ctx.toast(t("saved"));
        await ctx.refresh();
        return;
      }
      const onboarding = await get("/api/onboarding/status");
      const {plan} = await post("/api/onboarding/plan", {workspace, providers: onboarding.allowed_providers});
      dialog.close();
      reviewRouting(ctx, plan, result => { store.projectId = result.workspace.project_id; });
    }));
    const dialog = showDialog(t("addProject"), h("div", {class: "stack"}, h("p", {class: "wrap"}, folder),
      field(t("workspaceType"), type), error, submit));
  });
}

function handoffCard(card, task) {
  const facts = [
    [t("handoffStopped"), card.stop_reason],
    [t("handoffQualified"), card.qualification_reason],
    [t("handoffCheckpoint"), card.checkpoint_id],
    [t("handoffReset"), [card.reset_at && dateLabel(card.reset_at), t(card.reset_timing_source)].filter(Boolean).join(" · ")],
    [t("handoffUsage"), card.usage],
    [t("handoffCost"), card.cost],
  ];
  return h("article", {class: "card stack tight"},
    h("div", {class: "row between"}, h("strong", {class: "wrap"}, card.stopped_provider, " → ", card.successor_provider),
      h("span", {class: "muted"}, dateLabel(card.timestamp))),
    card.task_id !== task && h("span", {class: "muted wrap"}, card.task_id),
    facts.filter(([, value]) => value != null).map(([label, value]) =>
      h("p", {class: "wrap"}, h("span", {class: "muted"}, label), " · ", value)));
}

function trace(project, task) {
  const content = h("div", {class: "stack"}, t("loading"));
  const dialog = showDialog(t("trace"), content);
  void get(pathFor(project) + "/tasks/" + encodeURIComponent(task) + "/trace").then(data => {
    if (!dialog.open) return;
    const entries = h("ol", {class: "stack tight"}, data.entries.map(entry => {
      const label = labels[entry.kind]?.[locale.lang === "tr" ? 1 : 0] ?? entry.kind;
      const details = entry.data;
      return h("li", null, h("details", null,
        h("summary", null, dateLabel(entry.timestamp), " · ", label, " · ", details.provider || details.status || entry.role),
        h("pre", {class: "wrap"}, JSON.stringify(details, null, 2))));
    }));
    const cards = data.handoff_cards ?? [];
    content.replaceChildren(...(cards.length ? [h("section", {class: "stack tight"},
      h("h3", null, t("handoffCards")), cards.map(card => handoffCard(card, task)))] : []), entries);
  }).catch(problem => {
    if (dialog.open) content.textContent = problem.message;
  });
}

export function attribution(rows) {
  return h("div", {class: "stack tight"}, rows?.length ? rows.map(item =>
    h("p", {class: "wrap"}, [item.role, item.profile, item.model, item.effort]
      .filter(value => value && value !== "unknown").join(" · ") || t("noResults"))) : t("noResults"));
}

function jobCard(ctx, project, job) {
  const endpoint = pathFor(project) + "/tasks/" + encodeURIComponent(job.id);
  const error = errorBox();
  const group = jobGroup(job);
  const action = name => {
    const control = button(t(name), () => void run(control, error, async () => {
      await post(endpoint + "/" + name);
      await ctx.refresh();
    }));
    return control;
  };
  const persisted = !["starting", "queued"].includes(job.status);
  return h("article", {class: "card"},
    h("div", {class: "row between"}, h("h3", null, job.title),
      pill(t(job.status), group === "active" ? "info" : group === "waiting" ? "warn" : job.status === "succeeded" ? "ok" : "neutral")),
    h("p", {class: "muted"}, [job.provider, job.scope && t(job.scope === "workspace_write" ? "write" : "readOnly"), dateLabel(job.updated_at)]
      .filter(Boolean).join(" · ")),
    job.result && h("details", null, h("summary", null, t("result")), h("p", {class: "wrap"}, job.result)),
    job.error && h("p", {class: "wrap error"}, job.error),
    job.who_did_the_work?.length > 0 && h("details", null, h("summary", null, t("attribution")), attribution(job.who_did_the_work)),
    persisted && h("div", {class: "row"}, button(t("trace"), () => trace(project, job.id)),
      group !== "done" && action("cancel"),
      ["pending", "paused_quota", "blocked", "leased", "running"].includes(job.status) && action("resume")), error);
}

function proofSummary(proof) {
  const labels = {test: "proofTests", build: "proofBuild", lint: "proofLint"};
  const tones = {verified: "ok", contradicted: "danger", unverified: "warn"};
  return h("section", {class: "card stack tight"}, h("h3", null, t("proof")),
    proof?.claims.length ? h("ul", {class: "stack tight"}, proof.claims.map(claim =>
      h("li", null, h("div", {class: "row"}, h("strong", null, t(labels[claim.kind]), " · ", t(claim.claimed)),
        pill(t(claim.status), tones[claim.status])),
      claim.evidence.map(ref => h("p", {class: "muted wrap"},
        t(ref.source === "acceptance" ? "proofAcceptance" : "proofAttempt"),
        " · ", ref.report_sha256 ? h("span", {title: ref.report_sha256}, ref.report_sha256.slice(0, 12)) : ref.attempt_id,
        " #", ref.check_index, " · ", t("proofExit", {code: ref.exit_code}))))))
      : h("p", {class: "muted"}, t("proofNoClaims")));
}

function deliveryPreview(ctx, project, item) {
  const endpoint = pathFor(project) + "/deliverables/" + encodeURIComponent(item.task_id);
  const content = h("div", {class: "stack"}, t("loading"));
  const dialog = showDialog(t("preview"), content);
  void get(endpoint + "/preview").then(preview => {
    if (!dialog.open) return;
    const error = errorBox();
    const apply = primary(t("apply"), () => {
      const confirmError = errorBox();
      const confirm = primary(t("apply"), () => void run(confirm, confirmError, async () => {
        await post(endpoint + "/apply", {confirm: true, manifest_sha256: preview.manifest_sha256});
        confirmation.close();
        dialog.close();
        ctx.toast(t("applied"));
        await ctx.refresh();
      }));
      const confirmation = showDialog(t("apply"), h("div", {class: "stack"},
        h("p", null, t("applyPrompt")), confirmError, confirm));
    });
    const kinds = new Set(["add", "del", "meta", "hunk"]);
    const diff = h("pre", {class: "diff", tabindex: "0", "aria-label": t("preview")}, h("code", null,
      preview.lines.map(line => h("span", {class: kinds.has(line.kind) ? "diff-" + line.kind : ""},
        line.text, line.clipped ? "…" : ""))));
    content.replaceChildren(proofSummary(preview.proof), preview.binary ? h("p", null, t("binaryDiff")) : diff,
      ...[preview.truncated && h("p", {class: "muted"}, t("clippedDiff")), error,
        !item.applied && apply].filter(Boolean));
  }).catch(problem => {
    if (dialog.open) content.textContent = problem.message;
  });
}

function deliverable(ctx, project, item) {
  return h("article", {class: "card"}, h("h3", null, item.branch_name || item.task_id),
    item.verified ? h("div", {class: "row"}, pill(t(item.applied ? "applied" : "verified"), "ok"),
      h("span", {class: "muted"}, t("files", {count: item.file_count}), " · +", item.diff_summary.added,
        " / ~", item.diff_summary.modified, " / −", item.diff_summary.deleted)) : pill(t("unverified"), "danger"),
    item.verified && h("details", null, h("summary", null, t("files", {count: item.file_count})),
      h("ul", null, item.files.map(file => h("li", null, file.status, " · ", file.path)))),
    item.verified && h("div", {class: "row"}, button(t("preview"), () => deliveryPreview(ctx, project, item))));
}

export function mountProjects(ctx) {
  let tab = "jobs";
  let projects = [];
  let revision = "";
  let renderVersion = 0;
  const error = errorBox();
  const list = h("div", {class: "stack"});
  const select = h("select", {onchange: () => {
    store.projectId = select.value;
    void refresh();
  }});
  const add = primary(t("addProject"), () => addProject(ctx, projects.length > 0));
  const tabs = h("div", {class: "row tab-actions"}, ["jobs", "deliverables"].map(name =>
    button(t(name), event => {
      tab = name;
      for (const item of tabs.children) item.setAttribute("aria-pressed", String(item === event.currentTarget));
      void refresh();
    }, {"aria-pressed": String(name === tab)})));
  const scope = h("select", {onchange: () => { warning.hidden = scope.value === "read_only"; }},
    h("option", {value: "read_only"}, t("readOnly")), h("option", {value: "workspace_write"}, t("write")));
  const warning = h("p", {class: "pill warn", hidden: true}, t("writeHint"));
  const prompt = h("textarea", {required: true, maxlength: "2000"});
  const submit = primary(t("assign"), null, {type: "submit"});
  const form = h("form", {class: "card", hidden: true, onsubmit: event => {
    event.preventDefault();
    const text = prompt.value.trim();
    if (!text || !store.projectId) return;
    void run(submit, error, async () => {
      await post("/api/jobs", {project_id: store.projectId, prompt: text, scope: scope.value});
      if (prompt.value.trim() === text) prompt.value = "";
      ctx.toast(t("queued"));
      await refresh();
    });
  }}, field(t("assignment"), prompt), field(t("scope"), scope), warning, h("div", {class: "row"}, submit));
  const selection = field(t("project"), select);
  ctx.stage.append(h("section", {class: "view"}, h("header", {class: "row between"}, h("h1", null, t("projects")), add),
    selection, tabs, error, list, form));

  async function refresh() {
    const current = ++renderVersion;
    const view = tab;
    try {
      const data = await get("/api/projects");
      if (current !== renderVersion || ctx.signal.aborted) return;
      projects = data.projects;
      store.projectId = projects.some(project => project.id === store.projectId) ? store.projectId : projects[0]?.id || "";
      const project = store.projectId;
      const options = projects.map(item => [item.id, item.name]);
      if (JSON.stringify(options) !== JSON.stringify([...select.options].map(item => [item.value, item.textContent]))) {
        select.replaceChildren(...options.map(([value, name]) => h("option", {value}, name)));
      }
      select.value = project;
      selection.hidden = tabs.hidden = !project;
      form.hidden = !project || view !== "jobs";
      if (!project) {
        list.replaceChildren(empty(t("noProjects")));
        return;
      }
      const state = await get(pathFor(project) + (view === "deliverables" ? "/deliverables" : ""));
      if (current !== renderVersion || ctx.signal.aborted) return;
      const next = JSON.stringify([view, project, state.jobs, state.deliverables]);
      if (revision === next) return;
      revision = next;
      if (view === "deliverables") {
        list.replaceChildren(...(state.deliverables.length ? state.deliverables.map(item => deliverable(ctx, project, item))
          : [empty(t("noResults"))]));
      } else {
        list.replaceChildren(...["active", "waiting", "done"].map(group => {
          const jobs = state.jobs.filter(job => jobGroup(job) === group);
          return h("section", {class: "stack tight"}, h("h2", null, t(group), " · ", jobs.length),
            jobs.length ? jobs.map(job => jobCard(ctx, project, job)) : h("p", {class: "muted"}, t("noResults")));
        }));
        return state.jobs.some(job => jobGroup(job) === "active");
      }
    } catch (problem) {
      if (!ctx.signal.aborted && current === renderVersion && problem.name !== "AbortError") showError(error, problem);
    }
  }
  return {refresh};
}
