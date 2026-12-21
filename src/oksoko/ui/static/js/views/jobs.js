import {get} from "../api.js";
import {button, empty, errorBox, field, h, pill, showError} from "../dom.js";
import {dateLabel, locale, t} from "../i18n.js";
import {routeParam} from "../router.js";
import {jobGroup} from "../store.js";
import {openWorkDetails} from "./chat.js";
import {councilActive, councilResult, councilStatus, currentSynthesis, openCouncil, pendingFindings} from "./councils.js";
import {deliverable, jobCard} from "./projects.js";

const pathFor = project => "/api/projects/" + encodeURIComponent(project);
const entryPage = 50;
const projectPage = 12;
const text = (en, tr) => locale.lang === "tr" ? tr : en;

const labels = {
  work: () => text("Conversation work", "Sohbet işi"),
  task: () => text("Project task", "Proje görevi"),
  deliverable: () => t("deliverable"),
  council: () => text("Project council", "Proje konsülü"),
};
const statusLabels = {
  decision: () => text("Pending decisions", "Bekleyen kararlar"),
  active: () => text("In progress", "Süren işler"),
  waiting: () => text("Waiting", "Bekleyen işler"),
  done: () => text("Results", "Son sonuçlar"),
};
const groupOrder = Object.keys(statusLabels);

function workDecision(job) {
  if (job.status === "awaiting_approval") return Boolean(job.approval?.digest) && Date.parse(job.run_at) > Date.now();
  return job.status === "succeeded" && Boolean(job.review?.digest) && job.review.passed == null;
}

function workRow(job, projects) {
  const projectId = job.project_id ?? job.workspace_id ?? "";
  return {type: "work", projectId, project: projects.get(projectId), id: job.id, title: job.title,
    status: job.status, group: workDecision(job) ? "decision" : jobGroup(job) === "failed" ? "done" : jobGroup(job),
    updated: job.updated_at, provider: job.who_did_the_work?.find(item => item.profile)?.profile, data: job};
}

function projectRows(project, sources) {
  const tasks = sources.tasks?.jobs ?? [];
  const deliveries = sources.deliverables?.deliverables ?? [];
  const councils = sources.councils?.councils ?? [];
  const writable = sources.tasks?.writable === true && project.writable === true;
  const desc = {project, projectId: project.id, writable};
  return [
    ...tasks.map(task => ({...desc, type: "task", id: task.id, title: task.title, status: task.status,
      updated: task.updated_at, group: jobGroup(task) === "failed" ? "done" : jobGroup(task),
      provider: task.provider, data: task})),
    ...deliveries.map(item => {
      const decision = writable && item.verified === true && item.applied === false && item.file_count > 0;
      return {...desc, type: "deliverable", id: item.task_id, title: item.title || t("deliverable"),
        status: item.applied ? "applied" : item.verified ? "verified" : "unverified", group: decision ? "decision" : "done",
        data: item};
    }),
    ...councils.map(item => {
      const decisions = pendingFindings(item, writable).length;
      return {...desc, type: "council", id: item.council_id, title: labels.council(), status: item.status,
        group: councilActive(item) ? "active" : decisions ? "decision" : "done", decisions, data: item};
    }),
  ];
}

export function mountJobs(ctx) {
  const problem = errorBox();
  const notice = h("p", {class: "muted wrap", role: "status"});
  const list = h("div", {class: "stack"});
  const detail = h("div", {class: "stack", hidden: true});
  const search = h("input", {type: "search", oninput: resetPage});
  const option = (value, label) => h("option", {value}, label);
  const kind = h("select", {onchange: resetPage},
    option("", text("All types", "Tüm türler")), Object.entries(labels).map(([name, label]) => option(name, label())));
  const project = h("select", {onchange: () => { resetPage(); void refresh(true); }});
  const status = h("select", {onchange: resetPage},
    option("", text("All statuses", "Tüm durumlar")), groupOrder.map(group => option(group, statusLabels[group]())));
  const more = button(text("Show more results", "Daha fazla sonuç göster"), () => { shown += entryPage; render(); });
  const scanMore = button(text("Load more projects", "Daha fazla proje yükle"), () => {
    projectLimit += projectPage;
    void refresh(true);
  });
  const retry = button(t("retry"), () => void refresh(true));
  const content = h("div", {class: "stack"},
    h("div", {class: "jobs-filters"}, field(text("Search loaded records", "Yüklenen kayıtlarda ara"), search),
      field(text("Type", "Tür"), kind), field(t("project"), project), field(text("Status", "Durum"), status)),
    notice, problem, list, h("div", {class: "row"}, more, scanMore, retry));
  ctx.stage.append(h("section", {class: "view"}, content, detail));

  let projects = new Map();
  const scanned = new Map();
  let rows = [];
  let load;
  let loadAt = 0;
  let shown = entryPage;
  let projectLimit = projectPage;
  let selection = "";
  let populatedProjects;
  let savedScroll = 0;
  let triggerRecord;
  let savedListQuery = "";
  let forcedProject = routeParam("project") || "";

  function resetPage() {
    shown = entryPage;
    render();
  }

  function projectOptions() {
    const signature = JSON.stringify([...projects.values()].map(item => [item.id, item.name]));
    if (signature === populatedProjects) return;
    const target = project.value || forcedProject;
    project.replaceChildren(option("", text("All projects", "Tüm projeler")),
      option("unscoped", text("No project", "Projesiz")),
      ...[...projects.values()].map(item => option(item.id, item.name)));
    project.value = target && [...project.options].some(item => item.value === target) ? target : "";
    populatedProjects = signature;
  }

  function card(row) {
    const url = "#/jobs?" + new URLSearchParams({type: row.type, ...(row.projectId && {project: row.projectId}), id: row.id});
    const projectName = row.project?.name || (row.projectId || row.data.folder ? text("Project information unavailable", "Proje bilgisi yok")
      : text("No project", "Projesiz"));
    const badge = row.type === "council" ? councilResult(row.data) : t(row.status || "unknown");
    return h("article", {class: "card jobs-row"},
      h("div", {class: "row between"}, h("a", {href: url, class: "job-title", title: row.title, onclick: () => {
        savedScroll = window.scrollY;
        const filters = new URLSearchParams();
        if (kind.value) filters.set("type", kind.value);
        if (project.value) filters.set("project", project.value);
        if (status.value) filters.set("status", status.value);
        savedListQuery = filters.toString();
        triggerRecord = url;
      }}, row.title || row.id), pill(badge, row.group === "decision" ? "warn" : row.group === "active" ? "info" : "neutral")),
      h("p", {class: "muted wrap"}, [projectName, labels[row.type](), row.type === "council" && councilStatus(row.data),
        row.provider, row.updated && dateLabel(row.updated)]
        .filter(Boolean).join(" · ")));
  }

  function render() {
    if (ctx.signal.aborted || detail.hidden === false) return;
    const cachedWork = ctx.jobs();
    const projectItems = [...scanned.values()].flatMap(({item, sources}) => projectRows(item, sources));
    rows = [...(cachedWork ?? []).map(job => workRow(job, projects)), ...projectItems];
    const unique = new Map(rows.map(row => [JSON.stringify([row.type, row.projectId, row.id]), row]));
    rows = [...unique.values()].sort((a, b) => (b.updated || "").localeCompare(a.updated || ""));
    ctx.setProjectJobSummary?.({
      decisions: projectItems.filter(row => row.group === "decision").reduce((count, row) => count + (row.decisions || 1), 0),
      running: projectItems.filter(row => row.group === "active").length,
    });
    const filter = search.value.trim().toLocaleLowerCase(locale.lang);
    const matches = rows.filter(row => (!kind.value || row.type === kind.value)
      && (!project.value || (row.projectId || (row.data.folder ? "" : "unscoped")) === project.value)
      && (!status.value || row.group === status.value)
      && (!filter || [row.title, row.id, row.project?.name, row.provider, labels[row.type](), t(row.status || "unknown")]
        .filter(Boolean).join(" ").toLocaleLowerCase(locale.lang).includes(filter)));
    const gap = [...scanned.values()].filter(entry => entry.failures || entry.sources.councils?.unreadable).length;
    const limited = [...scanned.values()].some(entry => entry.sources.councils?.truncated || entry.sources.tasks?.jobs.length >= 25);
    const loading = !cachedWork && !matches.length && Boolean(load);
    notice.textContent = [
      text(`${unique.size} loaded records · ${scanned.size}/${projects.size} projects`,
        `${unique.size} kayıt yüklendi · ${scanned.size}/${projects.size} proje`),
      !cachedWork && text("Conversation work unavailable", "Sohbet işleri yüklenemedi"),
      gap && text(`${gap} project sources incomplete`, `${gap} proje kaynağı eksik`),
      [...scanned.values()].some(entry => entry.partialDecisions)
        && text("Some decision details were not loaded", "Bazı karar ayrıntıları yüklenmedi"),
      (limited || cachedWork?.length >= 100 || scanned.size < projects.size)
        && text("Showing part of the history", "Geçmişin bir bölümü gösteriliyor"),
    ].filter(Boolean).join(" · ");
    more.hidden = matches.length <= shown;
    scanMore.hidden = projectLimit >= projects.size;
    const page = groupOrder.flatMap(group => matches.filter(row => row.group === group)).slice(0, shown);
    list.replaceChildren(...(page.length ? groupOrder.flatMap(group => {
      const groupItems = page.filter(row => row.group === group);
      return groupItems.length ? [h("section", {class: "stack tight"}, h("h2", null, statusLabels[group]()), groupItems.map(card))] : [];
    }) : [empty(t(loading ? "loading" : "noResults"))]));
  }

  async function scan() {
    // A previous scan cannot attest to current project access or open findings.
    for (const entry of scanned.values()) {
      entry.item = {...entry.item, writable: false};
    }
    render();
    const payload = await get("/api/projects");
    if (ctx.signal.aborted) return;
    projects = new Map(payload.projects.map(item => [item.id, item]));
    for (const id of scanned.keys()) if (!projects.has(id)) scanned.delete(id);
    projectOptions();
    render();
    const selected = projects.get(project.value);
    const all = [...projects.values()];
    if (selected) all.splice(all.indexOf(selected), 1);
    const scope = (selected ? [selected, ...all] : all).slice(0, projectLimit);
    let index = 0;
    await Promise.all(Array.from({length: Math.min(2, scope.length)}, async () => {
      while (!ctx.signal.aborted && index < scope.length) {
        const item = scope[index++];
        const base = pathFor(item.id);
        const responses = await Promise.allSettled([get(base), get(base + "/deliverables"), get(base + "/councils")]);
        if (ctx.signal.aborted) return;
        const sources = Object.fromEntries(responses.flatMap((result, n) => result.status === "fulfilled"
          ? [[["tasks", "deliverables", "councils"][n], result.value]] : []));
        const entry = {item, sources, failures: responses.some(result => result.status === "rejected")};
        scanned.set(item.id, entry);
        render();
        // A council brief can include unresolved findings without delivered evidence.
        if (item.writable !== true || sources.tasks?.writable !== true) continue;
        const pending = (sources.councils?.councils ?? [])
          .filter(brief => currentSynthesis(brief) && brief.unresolved_count > 0);
        entry.partialDecisions = pending.length > 3;
        for (const brief of pending.slice(0, 3)) {
          if (ctx.signal.aborted) return;
          try {
            const latest = await get(base + "/councils/" + encodeURIComponent(brief.council_id));
            if (latest.project_id === item.id && latest.council_id === brief.council_id) {
              Object.assign(brief, latest);
            } else entry.failures = true;
          } catch {
            entry.failures = true;
          }
        }
        render();
      }
    }));
    if (!ctx.signal.aborted) showError(problem, null);
  }

  async function refresh(force = false) {
    if (detail.hidden === false || ctx.signal.aborted) return false;
    if (!load && (force === true || Date.now() >= loadAt)) {
      load = scan().catch(error => {
        if (!ctx.signal.aborted && error.name !== "AbortError") showError(problem, error);
      }).finally(() => { load = null; loadAt = Date.now() + 30_000; render(); });
    }
    render();
    return rows.some(row => row.group === "active");
  }

  function locationChanged() {
    const id = routeParam("id");
    const type = routeParam("type");
    const projectId = routeParam("project") || "";
    const key = JSON.stringify([type, projectId, id]);
    if (selection === key) return Boolean(id);
    selection = key;
    if (!id) {
      content.hidden = false;
      detail.hidden = true;
      detail.replaceChildren();
      kind.value = Object.hasOwn(labels, type) ? type : "";
      status.value = Object.hasOwn(statusLabels, routeParam("status")) ? routeParam("status") : "";
      if (projectId !== forcedProject) {
        forcedProject = projectId;
        populatedProjects = null;
        project.value = "";
        projectOptions();
      }
      render();
      if (triggerRecord) {
        window.scrollTo(0, savedScroll);
        [...list.querySelectorAll("a")].find(link => link.hash === triggerRecord)?.focus({preventScroll: true});
      }
      void refresh();
      return false;
    }
    if (type === "council") loadAt = 0;
    content.hidden = true;
    detail.hidden = false;
    const back = h("a", {class: "button", href: "#/jobs" + (savedListQuery ? "?" + savedListQuery : "")}, t("navJobs"));
    const body = h("div", {class: "stack"}, t("loading"));
    detail.replaceChildren(back, body);
    back.focus();
    void (async () => {
      if (!Object.hasOwn(labels, type)) throw new Error(t("noResults"));
      if (type === "work") {
        const {job} = await get("/api/work/" + encodeURIComponent(id));
        if (selection !== key || ctx.signal.aborted) return;
        if ((job.project_id ?? job.workspace_id ?? "") !== projectId) throw new Error(t("noResults"));
        body.replaceChildren(h("h1", null, job.title), button(t("workDetails"), () => openWorkDetails(ctx, job)));
        return;
      }
      const {projects: entries} = await get("/api/projects");
      if (selection !== key || ctx.signal.aborted) return;
      const item = entries.find(entry => entry.id === projectId);
      if (!item) throw new Error(t("noResults"));
      const base = pathFor(projectId);
      if (type === "council") {
        await openCouncil(ctx, item, id, body, () => selection === key);
        return;
      }
      if (type === "deliverable") {
        const target = base + "/deliverables/" + encodeURIComponent(id);
        const result = await get(target);
        if (selection !== key || ctx.signal.aborted) return;
        const deliveryContext = {...ctx, refresh: async () => {
          const latest = await get(target);
          if (selection === key && !ctx.signal.aborted) {
            body.replaceChildren(h("h1", null, item.name), deliverable(deliveryContext, item, latest));
          }
        }};
        body.replaceChildren(h("h1", null, item.name), deliverable(deliveryContext, item, result));
        return;
      }
      async function refreshTask() {
        const state = await get(base);
        if (selection !== key || ctx.signal.aborted) return;
        const job = state.jobs.find(entry => entry.id === id || entry.submission_id === id);
        if (!job) throw new Error(t("noResults"));
        body.replaceChildren(h("h1", null, item.name), jobCard({...ctx, refresh: refreshTask}, item, job, state.writable !== false));
      }
      await refreshTask();
    })().catch(error => {
      if (selection === key && !ctx.signal.aborted) body.replaceChildren(h("p", {class: "error"}, error.message));
    });
    return true;
  }

  return {refresh, update: render, locationChanged};
}
