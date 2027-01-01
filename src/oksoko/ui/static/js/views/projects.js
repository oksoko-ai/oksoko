import {get, post, remove} from "../api.js";
import {button, empty, errorBox, field, h, pill, primary, promptCounter, run, showDialog, showError} from "../dom.js";
import {dateLabel, effortLabel, modelLabel, locale, reasonLabel, t} from "../i18n.js";
import {activeProjectSubmissions, jobGroup, markProjectSubmission, projectSubmissionUnconfirmed,
  projectSubmissionWasRefused, store} from "../store.js";
import {agentLink} from "../router.js";
import {agentLabel, agentReason} from "./agents.js";

const types = ["development", "research", "social_media", "general_chat",
  "personal_assistant", "marketing", "business", "custom"];
const providerLabel = (ctx, id) => agentLabel(ctx.agents?.()?.find(agent => agent.id === id) ?? {id});
const policyLabel = id => id == null ? t("automatic") : t("policy_" + id);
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
  const list = h("ul", null, plan.blockers.map(item => h("li", null,
    item.provider && h("a", {href: agentLink(item.provider), onclick: () => dialog.close()}, providerLabel(ctx, item.provider)),
    item.provider && " · ", agentReason(item.reason, t("blocked")))));
  const providers = ids => ids.map(id => providerLabel(ctx, id)).join(", ");
  const dialog = showDialog(t("reviewPlan"), h("div", {class: "stack"},
    plan.workspace && h("p", {class: "wrap"}, plan.workspace.folder),
    h("div", {class: "stack tight"}, h("strong", null, t("providers")),
      h("p", {class: "wrap"}, providers(changes.allowed_providers.before), " → ", providers(changes.allowed_providers.after)),
      h("strong", null, t("policy")), h("p", null, policyLabel(changes.routing_policy.before),
        " → ", policyLabel(changes.routing_policy.after))),
    plan.blockers.length > 0 && h("div", {class: "stack tight"}, h("p", null, t("blockedPlan")), list,
      h("a", {class: "button", href: "#/agents", onclick: () => dialog.close()}, t("openAgents")),
      plan.blockers.some(item => item.reason === "routing_policy") && h("a", {
        class: "button", href: "#/settings?tab=routing", onclick: () => dialog.close(),
      }, t("routing"))),
    waiting, error, submit));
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

function handoffCard(ctx, card, task) {
  const facts = [
    [t("handoffStopped"), card.stop_reason],
    [t("handoffQualified"), card.qualification_reason],
    [t("handoffCheckpoint"), locale.mode === "expert" ? card.checkpoint_id : null],
    [t("handoffReset"), [card.reset_at && dateLabel(card.reset_at), t(card.reset_timing_source ?? "unknown")].filter(Boolean).join(" · ")],
    [t("handoffUsage"), card.usage],
    [t("handoffCost"), card.cost],
  ];
  return h("article", {class: "card stack tight"},
    h("div", {class: "row between"}, h("strong", {class: "wrap"}, providerLabel(ctx, card.stopped_provider), " → ",
      providerLabel(ctx, card.successor_provider)),
      h("span", {class: "muted"}, dateLabel(card.timestamp))),
    locale.mode === "expert" && card.task_id !== task && h("span", {class: "muted wrap"}, card.task_id),
    facts.filter(([, value]) => value != null).map(([label, value]) =>
      h("p", {class: "wrap"}, h("span", {class: "muted"}, label), " · ", value)));
}

function trace(ctx, project, task, reason = null) {
  const content = h("div", {class: "stack"}, t("loading"));
  const dialog = showDialog(t(reason === null ? "trace" : "workWhyFailed"), content);
  void get(pathFor(project) + "/tasks/" + encodeURIComponent(task) + "/trace").then(data => {
    if (!dialog.open) return;
    const failed = data.entries.filter(({kind, data}) => kind === "attempt" &&
      (["failed", "not_started", "launch_uncertain"].includes(data.status) ||
        (data.error_kind && !["none", "canceled"].includes(data.error_kind)))).at(-1);
    const entries = h("ol", {class: "stack tight"}, data.entries.map(entry => {
      const label = labels[entry.kind]?.[locale.lang === "tr" ? 1 : 0] ?? t(entry.kind);
      const details = entry.data;
      const attemptReason = entry.kind === "attempt" && (details.error_message || details.error_kind);
      const focused = reason !== null && entry === failed;
      return h("li", null, h("details", {open: focused},
        h("summary", null, focused ? t("workFailedAttempt") + " · " : "", dateLabel(entry.timestamp),
          " · ", label, " · ", details.provider ? providerLabel(ctx, details.provider) : t(details.status || entry.role)),
        attemptReason && attemptReason !== "none" && h("p", {class: "error wrap"}, reasonLabel(attemptReason)),
        locale.mode === "expert" && h("pre", {class: "wrap"}, JSON.stringify(details, null, 2))));
    }));
    const cards = data.handoff_cards ?? [];
    content.replaceChildren(...[
      reason && h("p", {class: "wrap error"}, reasonLabel(reason)),
      cards.length > 0 && h("section", {class: "stack tight"},
        h("h3", null, t("handoffCards")), cards.map(card => handoffCard(ctx, card, task))),
      entries,
    ].filter(Boolean));
  }).catch(problem => {
    if (dialog.open && problem.name !== "AbortError") content.replaceChildren(
      reason && h("p", {class: "error wrap"}, reasonLabel(reason)),
      h("p", {class: "error wrap"}, problem.message));
  });
}

function projectDialog(ctx, title, content) {
  const dialog = showDialog(t(title), content);
  const close = () => dialog.close();
  ctx.signal.addEventListener("abort", close, {once: true});
  dialog.addEventListener("close", () => ctx.signal.removeEventListener("abort", close), {once: true});
  return dialog;
}

function reportDetails(data) {
  return h("details", null, h("summary", null, t("details")),
    h("pre", {class: "wrap"}, JSON.stringify(data, null, 2)));
}

function inspect(ctx, title, request, render) {
  const content = h("div", {class: "stack"}, h("p", {role: "status"}, t("loading")));
  const dialog = projectDialog(ctx, title, content);
  void request().then(data => {
    if (dialog.open) content.replaceChildren(render(data));
  }).catch(problem => {
    if (dialog.open) content.textContent = problem.message;
  });
}

function routingResult(ctx, data) {
  return h("div", {class: "stack tight"},
    h("p", null, t("selectedProvider"), " · ",
      data.selected_provider ? providerLabel(ctx, data.selected_provider) : t("noResults")),
    data.reason && h("p", {class: "wrap"}, data.reason),
    reportDetails(data));
}

const mediaActions = {
  office_text: "office_xml", pdf_text: "pdftotext", image_info: "magick", media_info: "ffprobe",
};

function mediaExtract(ctx, project) {
  inspect(ctx, "mediaExtract", () => get("/api/media/tools"), ({tools, limits}) => {
    const error = errorBox();
    const result = h("div", {class: "stack", "aria-live": "polite"});
    const action = h("select", {disabled: !project.writable}, Object.entries(mediaActions).map(([name, tool]) =>
      h("option", {value: name, disabled: !tools[tool].available}, tools[tool].available
        ? t("media_" + name) : t("mediaUnavailable", {name: t("media_" + name)}))));
    const relativePath = h("input", {required: true, spellcheck: "false", disabled: !project.writable});
    const extract = primary(t("mediaExtract"), null, {type: "submit", disabled: !project.writable});
    const form = h("form", {class: "stack", onsubmit: event => {
      event.preventDefault();
      void run(extract, error, async () => {
        result.replaceChildren(h("p", {role: "status"}, t("loading")));
        try {
          const data = await post(pathFor(project.id) + "/media/extract", {
            relative_path: relativePath.value, action: action.value,
          });
          result.replaceChildren(h("pre", {class: "wrap", tabindex: "0"}, data.text ??
            JSON.stringify(data.metadata, null, 2)));
        } finally {
          if (result.firstChild?.getAttribute("role") === "status") result.replaceChildren();
        }
      });
    }}, field(t("mediaRelativePath"), relativePath), field(t("mediaAction"), action), extract);
    return h("div", {class: "stack"}, form, error, result,
      h("details", null, h("summary", null, t("mediaToolsAndLimits")),
        h("ul", null, Object.entries(tools).map(([name, tool]) => {
          const label = name === "office_xml" ? t("mediaOfficeXml") : name;
          return h("li", null, tool.available ? label : t("mediaUnavailable", {name: label}));
        })),
        h("ul", null, Object.entries(limits.max_bytes).map(([kind, size]) =>
          h("li", null, t("media_" + kind), " · ", size / (1024 * 1024), " MiB")))));
  });
}

function projectSettings(ctx, project) {
  const endpoint = pathFor(project.id);
  inspect(ctx, "projectSettings", () => get(endpoint), ({settings, writable}) => {
    const error = errorBox();
    const toggles = ["auto_failover", "auto_resume", "guardian_enabled"].map(name => [
      name, h("input", {type: "checkbox", checked: settings[name], disabled: !writable}),
    ]);
    const workers = h("input", {
      type: "number", min: 1, max: 8, value: settings.max_parallel_workers ?? "",
      placeholder: t("automatic"), disabled: !writable,
    });
    const providers = [...new Set([...project.providers, ...Object.keys(settings.quota_reserves)])];
    const reserves = providers.map(name => [name, h("input", {
      type: "number", min: 0, max: 95, step: "any", value: settings.quota_reserves[name] ?? "",
      placeholder: t("automatic"), disabled: !writable,
    })]);
    const save = primary(t("save"), null, {type: "submit", disabled: !writable});
    const resume = toggles.find(([name]) => name === "auto_resume")[1];
    const pause = button(t("pauseProject"), () => void run(pause, error, async () => {
      await post(endpoint + "/pause");
      settings.auto_resume = resume.checked = false;
      ctx.toast(t("projectPaused"));
      await ctx.refresh();
    }), {disabled: !writable});
    return h("form", {class: "stack", onsubmit: event => {
      event.preventDefault();
      void run(save, error, async () => {
        const patch = Object.fromEntries(toggles.filter(([name, input]) => settings[name] !== input.checked)
          .map(([name, input]) => [name, input.checked]));
        const limit = workers.value === "" ? null : workers.valueAsNumber;
        if (limit !== settings.max_parallel_workers) patch.max_parallel_workers = limit;
        const changed = reserves.map(([name, input]) => [name, input.value === "" ? null : input.valueAsNumber])
          .filter(([name, value]) => (settings.quota_reserves[name] ?? null) !== value);
        if (changed.length) patch.quota_reserves = Object.fromEntries(changed);
        if (Object.keys(patch).length) {
          const result = await post(endpoint + "/settings", patch);
          Object.assign(settings, result.settings);
          ctx.toast(t("saved"));
          await ctx.refresh();
        }
      });
    }}, toggles.map(([name, input]) => h("label", {class: "row"}, input, t(name))),
    h("details", {open: locale.mode === "expert"}, h("summary", null, t("advanced")),
      field(t("max_parallel_workers"), workers),
      reserves.length > 0 && h("fieldset", {class: "stack tight"},
        h("legend", null, t("runtimeReserves")), reserves.map(([name, input]) => field(providerLabel(ctx, name), input)))),
    error, h("div", {class: "row"}, save, pause));
  });
}

function handover(ctx, project, writable) {
  const endpoint = pathFor(project.id) + "/handover";
  const target = h("select", null, project.providers.map(name => h("option", {value: name}, name)));
  const result = h("div", {class: "stack tight"});
  const error = errorBox();
  const preview = button(t("reviewPlan"), () => void run(preview, error, async () => {
    result.replaceChildren();
    const target_provider = target.value;
    const plan = await post(endpoint, {target_provider, confirm: false});
    if (!dialog.open || target_provider !== target.value) return;
    const confirm = primary(t("confirmHandover"), () => void run(confirm, error, async () => {
      await post(endpoint, {target_provider, confirm: true});
      dialog.close();
      ctx.toast(t("saved"));
      await ctx.refresh();
    }), {disabled: !writable || !plan.eligible_targets.includes(target_provider)});
    result.replaceChildren(routingResult(ctx, plan), confirm);
  }), {disabled: !project.providers.length});
  target.addEventListener("change", () => result.replaceChildren());
  const dialog = projectDialog(ctx, "manualHandover",
    h("div", {class: "stack"}, field(t("targetProvider"), target), preview, result, error));
}

function rerun(ctx, endpoint, writable) {
  inspect(ctx, "rerunTask", () => get(endpoint + "/trace"), ({task, entries}) => {
    const checkpoints = entries.filter(entry => entry.kind === "checkpoint" && entry.lane === task.task_id);
    const checkpoint = h("select", null, h("option", {value: ""}, t("fromStart")),
      checkpoints.map(entry => h("option", {value: entry.data.checkpoint_id},
        dateLabel(entry.timestamp) + " · " + entry.data.checkpoint_id)));
    const result = h("div", {class: "stack tight"});
    const error = errorBox();
    const preview = button(t("reviewPlan"), () => void run(preview, error, async () => {
      result.replaceChildren();
      const selected = checkpoint.value;
      const options = selected ? {from_checkpoint: selected} : {};
      const plan = await post(endpoint + "/rerun", {...options, confirm: false});
      if (!result.isConnected || selected !== checkpoint.value) return;
      const acknowledgements = plan.replay_risks.map(risk => [risk, h("input", {type: "checkbox"})]);
      const confirm = primary(t("confirmRerun"), () => void run(confirm, error, async () => {
        const dialog = result.closest("dialog");
        const controls = [checkpoint, preview, ...acknowledgements.map(([, input]) => input)];
        for (const control of controls) control.disabled = true;
        try {
          await post(endpoint + "/rerun", {...options, confirm: true,
            ack_replay_risk: acknowledgements.filter(([, input]) => input.checked).map(([risk]) => risk)});
        } finally {
          for (const control of controls) control.disabled = false;
        }
        if (dialog.open) dialog.close();
        ctx.toast(t("rerunFinished"));
        await ctx.refresh();
      }), {disabled: !writable || acknowledgements.length > 0});
      for (const [, input] of acknowledgements) {
        input.addEventListener("change", () => {
          confirm.disabled = !writable || acknowledgements.some(([, check]) => !check.checked);
        });
      }
      result.replaceChildren(routingResult(ctx, plan),
        ...acknowledgements.map(([risk, input]) => h("label", {class: "row"}, input, t("replay_" + risk))), confirm);
    }));
    checkpoint.addEventListener("change", () => result.replaceChildren());
    return h("div", {class: "stack"}, field(t("checkpoint"), checkpoint), preview, result, error);
  });
}

function artifacts(ctx, project) {
  const endpoint = pathFor(project) + "/artifacts";
  inspect(ctx, "artifacts", () => get(endpoint), data => {
    const list = h("div", {class: "stack tight"});
    const error = errorBox();
    const path = h("input", {required: true, disabled: !data.writable});
    const add = primary(t("registerArtifact"), null, {type: "submit", disabled: !data.writable});
    const form = h("form", {class: "stack tight", onsubmit: event => {
      event.preventDefault();
      void run(add, error, async () => {
        await post(endpoint, {path: path.value});
        path.value = "";
        render(await get(endpoint));
      });
    }}, field(t("artifactPath"), path), add);
    function render({artifacts, writable}) {
      list.replaceChildren(...(artifacts.length ? artifacts.map(item => {
        const discard = button(t("removeRegistration"), () => void run(discard, error, async () => {
          await remove(endpoint + "/" + encodeURIComponent(item.artifact_id));
          render(await get(endpoint));
        }), {disabled: !writable});
        return h("article", {class: "card stack tight"}, h("strong", {class: "wrap"}, item.relative_path),
          h("span", {class: "muted"}, item.mime_type, " · ", t("bytes", {count: item.size_bytes})),
          h("code", {class: "wrap"}, item.sha256), discard);
      }) : [empty(t("noResults"))]));
    }
    render(data);
    return h("div", {class: "stack"}, list, form, error);
  });
}

export function attribution(rows) {
  return h("div", {class: "stack tight"}, rows?.length ? rows.map(item =>
    h("p", {class: "wrap"}, [item.role, item.profile, modelLabel(item), effortLabel(item)]
      .filter(value => value && value !== "unknown").join(" · ") || t("noResults"))) : t("noResults"));
}

const fleetEndpoint = "/api/fleets";
const fleetPath = name => fleetEndpoint + "/" + encodeURIComponent(name);
const roster = value => value.split(/[,\n]/).map(member => member.trim()).filter(Boolean);

function fleets(ctx, project) {
  inspect(ctx, "fleets", () => get(fleetEndpoint), data => {
    const list = h("div", {class: "stack tight"});
    const name = h("input", {required: true, maxlength: 64, disabled: !data.writable});
    const members = h("textarea", {required: true, disabled: !data.writable});
    const error = errorBox();
    const save = primary(t("save"), null, {type: "submit", disabled: !data.writable});
    const form = h("form", {class: "stack tight", onsubmit: event => {
      event.preventDefault();
      void run(save, error, async () => {
        await post(fleetEndpoint, {name: name.value.trim(), members: roster(members.value)});
        render(await get(fleetEndpoint));
      });
    }}, field(t("fleetName"), name), field(t("fleetMembers"), members), save);
    function render({fleets, writable}) {
      const rows = Object.entries(fleets).sort(([left], [right]) => left.localeCompare(right));
      list.replaceChildren(...(rows.length ? rows.map(([key, specs]) => {
        const discard = button(t("removeFleet"), () => void run(discard, error, async () => {
          await remove(fleetPath(key));
          render(await get(fleetEndpoint));
        }), {disabled: !writable});
        return h("article", {class: "card stack tight"}, h("strong", null, key),
          h("p", {class: "wrap muted"}, specs.join(", ")),
          h("div", {class: "row"},
            button(t("fleetEligibility"), () => inspect(ctx, "fleetEligibility",
              () => post(fleetPath(key) + "/preview", {project_id: project}), result =>
                h("div", {class: "stack tight"}, result.members.map(item =>
                  h("p", null, item.spec, " · ", t(item.eligible ? "eligible" : "blocked"))), reportDetails(result))),
            {disabled: !project}),
            button(t("edit"), () => {
              name.value = key;
              members.value = specs.join("\n");
              name.focus();
            }, {disabled: !writable}), discard));
      }) : [empty(t("noResults"))]));
    }
    render(data);
    return h("div", {class: "stack"}, list, form, error);
  });
}

function compare(ctx, project) {
  inspect(ctx, "comparePatches", () => get(fleetEndpoint), ({fleets, writable}) => {
    const fleet = h("select", null, h("option", {value: ""}, t("manualCandidates")),
      Object.keys(fleets).sort().map(value => h("option", {value}, value)));
    const candidates = h("textarea", {required: true});
    const prompt = h("textarea", {required: true, maxlength: 2000});
    const error = errorBox();
    const result = h("div", {class: "stack tight", "aria-live": "polite"});
    const submit = primary(t("runComparison"), null, {type: "submit", disabled: !writable});
    fleet.addEventListener("change", () => { candidates.disabled = Boolean(fleet.value); });
    return h("form", {class: "stack", onsubmit: event => {
      event.preventDefault();
      void run(submit, error, async () => {
        result.replaceChildren(h("p", null, t("running")));
        try {
          const selection = fleet.value ? {fleet: fleet.value} : {candidates: roster(candidates.value)};
          const report = await post(pathFor(project.id) + "/deliverables/compare", {prompt: prompt.value, ...selection});
          result.replaceChildren(...report.candidates.map(item => h("article", {class: "card stack tight"},
            h("strong", null, item.spec, " · ", t(item.status)),
            item.error_message && h("p", {class: "wrap"}, item.error_message),
            item.manifest_sha256 && button(t("preview"), () => {
              deliveryPreview(ctx, project, {task_id: item.task_id, applied: false});
            }),
            reportDetails(item))));
          await ctx.refresh();
        } catch (problem) {
          result.replaceChildren();
          throw problem;
        }
      });
    }}, field(t("fleets"), fleet), field(t("fleetMembers"), candidates), field(t("assignment"), prompt),
    h("p", {class: "muted"}, t("compareHint")), submit, result, error);
  });
}

const deliveryUnfinishedMark = item => item?.unfinished && !item.applied
  ? pill(t("deliveryUnfinished"), "warn") : null;
const deliveryUnfinishedHint = item => item?.unfinished
  ? h("p", {class: "error wrap"}, item.error_message || t("deliveryUnfinishedHint")) : null;

function deliveryForJob(job, deliveries) {
  return job.scope === "workspace_write" && ["succeeded", "needs_review"].includes(job.status)
    ? deliveries.get(job.id) : undefined;
}

export function jobCard(ctx, project, job, writable, delivery) {
  const endpoint = pathFor(project.id) + "/tasks/" + encodeURIComponent(job.id);
  const error = errorBox();
  const group = jobGroup(job);
  const action = name => {
    const control = button(t(name), () => void run(control, error, async () => {
      await post(endpoint + "/" + name);
      await ctx.refresh();
    }));
    return control;
  };
  const persisted = !["starting", "queued"].includes(job.status) && !String(job.id || "").startsWith("web-");
  const reason = job.error_detail || job.error;
  const tone = {active: "info", waiting: "warn", failed: "danger"}[group] || (job.status === "succeeded" ? "ok" : "neutral");
  return h("article", {class: "card"},
    h("div", {class: "row between"}, h("h3", null, job.title),
      h("div", {class: "row"}, pill(t(job.status), tone), deliveryUnfinishedMark(delivery))),
    h("p", {class: "muted"}, [job.provider && providerLabel(ctx, job.provider), job.scope && t(job.scope === "workspace_write" ? "write" : "readOnly"),
      job.effort_evidence && effortLabel(job), dateLabel(job.updated_at)]
      .filter(Boolean).join(" · ")),
    job.result && h("details", null, h("summary", null, t("result")), h("p", {class: "wrap"}, job.result)),
    reason && h("p", {class: "wrap error"}, reasonLabel(reason)),
    deliveryUnfinishedHint(delivery),
    job.warnings?.map(warning => h("p", {class: "wrap error"}, warning)),
    job.who_did_the_work?.length > 0 && h("details", null, h("summary", null, t("attribution")), attribution(job.who_did_the_work)),
    persisted && h("div", {class: "row"},
      job.status === "failed" && button(t("workWhyFailed"), () => trace(ctx, project.id, job.id, reason || "")),
      delivery?.verified && button(t("preview"), () => deliveryPreview(ctx, project, delivery)),
      button(t("trace"), () => trace(ctx, project.id, job.id)),
      locale.mode === "expert" && button(t("workerReports"), () => inspect(ctx, "workerReports", () => get(endpoint + "/reports"), ({reports}) =>
        reports.length ? h("ul", {class: "stack tight"}, reports.map(item => h("li", null,
          h("strong", null, t("reportKind_" + item.kind), " · ", dateLabel(item.updated_at)),
          h("p", {class: "wrap"}, item.message),
          item.advisory_only && h("p", {class: "muted"}, t("reportAdvisory"))))) : empty(t("noResults")))),
      job.role === "director" && button(t("rerunTask"), () => rerun(ctx, endpoint, writable)),
      writable && ["active", "waiting"].includes(group) && action("cancel"),
      writable && ["pending", "paused_quota", "blocked", "leased", "running"].includes(job.status) && action("resume")), error);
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
  const endpoint = pathFor(project.id) + "/deliverables/" + encodeURIComponent(item.task_id);
  const content = h("div", {class: "stack"}, t("loading"));
  const dialog = showDialog(t("preview"), content);
  const hasExclusions = delivery => delivery.excluded_count || delivery.excluded_files?.length
    || delivery.excluded_paths?.length || delivery.skipped_sensitive_files?.length || delivery.ignored_files?.length;
  void get(endpoint + "/preview").then(async preview => {
    if (!dialog.open) return;
    const delivery = !hasExclusions(item) && item.manifest_sha256 === preview.manifest_sha256
      && Number.isInteger(item.file_count) ? item : await get(endpoint);
    if (!dialog.open) return;
    const sameManifest = delivery.verified && delivery.manifest_sha256 === preview.manifest_sha256;
    const exclusions = sameManifest ? [...(delivery.excluded_files ?? [])] : [];
    const excluded = sameManifest && hasExclusions(delivery);
    if (excluded) {
      const listed = new Set(exclusions.map(file => file.path));
      const sensitive = new Set(delivery.skipped_sensitive_files ?? []);
      for (const path of new Set([...sensitive, ...(delivery.ignored_files ?? []), ...(delivery.excluded_paths ?? [])])) {
        if (!listed.has(path)) {
          exclusions.push({path, includable: false, reason: sensitive.has(path) ? "sensitive_or_secret" : "protected_or_unavailable"});
        }
      }
    }
    const canWrite = sameManifest && Number.isInteger(delivery.file_count) && !delivery.applied
      && preview.unrelated_changed_files !== null && project.writable !== false;
    const selected = new Set();
    const reasons = {
      safe_to_include: "deliveryEligible",
      sensitive_or_secret: "deliverySensitivePaths",
      protected_or_unavailable: "deliveryUnavailable",
    };
    const kinds = new Set(["add", "del", "meta", "hunk"]);
    const renderDiff = data => data.binary ? h("p", null, t("binaryDiff"))
      : h("pre", {class: "diff", tabindex: "0", "aria-label": t("preview")}, h("code", null,
        data.lines.map(line => h("span", {class: kinds.has(line.kind) ? "diff-" + line.kind : ""},
          line.text, line.clipped ? "…" : ""))));
    const reviewError = errorBox();
    const showConfirmation = (approval, selection) => {
      const confirmError = errorBox();
      const confirm = primary(t("apply"), () => void run(confirm, confirmError, async () => {
        await post(endpoint + "/apply", {
          confirm: true, manifest_sha256: approval.manifest_sha256,
          ...(selection.length ? {include_excluded: selection, approval_sha256: approval.approval_sha256} : {}),
        });
        confirmation.close();
        dialog.close();
        ctx.toast(t("applied"));
        await ctx.refresh();
      }));
      const confirmation = showDialog(t("apply"), h("div", {class: "stack"},
        h("p", null, t("applyPromptCount", {count: approval.file_count ?? delivery.file_count, project: project.name})),
        ...(selection.length ? [
          h("ul", null, approval.included_files.map(file => h("li", {class: "wrap"}, file.path))),
          renderDiff(approval), approval.truncated && h("p", {class: "muted"}, t("clippedDiff")),
        ].filter(Boolean) : []), confirmError, confirm));
    };
    const reject = button(t("deliveryReject"), () => {
      const rejectError = errorBox();
      const confirm = primary(t("deliveryReject"), () => void run(confirm, rejectError, async () => {
        await post(endpoint + "/discard", {confirm: true, manifest_sha256: preview.manifest_sha256});
        rejection.close();
        dialog.close();
        ctx.toast(t("deliveryRejected"));
        await ctx.refresh();
      }));
      const rejection = showDialog(t("deliveryReject"), h("div", {class: "stack"},
        h("p", null, t("deliveryRejectPrompt")), rejectError, confirm));
    });
    const canReject = sameManifest && !delivery.applied && project.writable !== false;
    const canApply = canWrite && (!excluded || exclusions.some(file => file.includable));
    const review = primary(t(excluded ? "deliveryReviewSelection" : "apply"), async () => {
      if (!excluded) {
        showConfirmation(preview, []);
        return;
      }
      const selection = Array.from(selected);
      await run(review, reviewError, async () => {
        const approval = await post(endpoint + "/include-preview", {
          manifest_sha256: preview.manifest_sha256, include_excluded: selection,
        });
        if (!dialog.open) return;
        if (approval.manifest_sha256 !== preview.manifest_sha256
            || !approval.approval_sha256 || approval.unrelated_changed_files === null) {
          throw new Error(t("deliveryCheckoutUnreadable"));
        }
        showConfirmation(approval, selection);
      });
      review.disabled = !selected.size;
    });
    review.disabled = Boolean(excluded);
    const exclusionDetails = excluded ? h("section", {class: "stack tight"},
      h("p", {class: canWrite && exclusions.some(file => file.includable) ? "muted" : "error"},
        t(canWrite && exclusions.some(file => file.includable) ? "deliverySelectIgnored" : "deliveryExclusionsRefusal")),
      h("ul", null, exclusions.map(file => h("li", {class: "wrap"},
        canWrite && file.includable ? h("label", null, h("input", {type: "checkbox", onchange: event => {
          if (event.currentTarget.checked) selected.add(file.path);
          else selected.delete(file.path);
          review.disabled = !selected.size;
        }}), " ", file.path) : file.path,
        " · ", t(reasons[file.reason] ?? "deliveryUnavailable"))))) : null;
    const unreadable = preview.unrelated_changed_files === null
      ? h("p", {class: "error"}, t("deliveryCheckoutUnreadable")) : null;
    const unrelated = preview.unrelated_changed_files?.length
      ? h("section", {class: "stack tight"}, h("h3", null, t("unrelatedLocalChanges")),
        h("ul", null, preview.unrelated_changed_files.map(path => h("li", {class: "wrap"}, path)))) : null;
    const unfinished = deliveryUnfinishedHint(delivery);
    content.replaceChildren(proofSummary(preview.proof), ...[unfinished, exclusionDetails, unreadable, unrelated].filter(Boolean),
      renderDiff(preview),
      ...[preview.truncated && h("p", {class: "muted"}, t("clippedDiff")),
        (canApply || canReject) && h("footer", {class: "delivery-actions stack"}, reviewError,
          canApply && review, canReject && reject)].filter(Boolean));
  }).catch(problem => {
    if (dialog.open) content.textContent = problem.message;
  });
}

export function deliverable(ctx, project, item) {
  return h("article", {class: "card"}, h("h3", null, item.title || (locale.mode === "expert" ? item.branch_name || item.task_id : t("deliverable"))),
    item.verified ? h("div", {class: "row"}, pill(t(item.applied ? "applied" : "verified"), "ok"),
      deliveryUnfinishedMark(item),
      h("span", {class: "muted"}, t("files", {count: item.file_count}), " · ", t("diffSummary", item.diff_summary))) : pill(t("unverified"), "danger"),
    item.error_message && h("p", {class: "error wrap"}, item.error_message),
    item.verified && h("details", null, h("summary", null, t("files", {count: item.file_count})),
      h("ul", null, item.files.map(file => h("li", null, t("fileChange_" + file.status), " · ", file.path)))),
    item.verified && h("div", {class: "row delivery-actions"}, button(t("preview"), () => deliveryPreview(ctx, project, item)),
      project.writable && button(t("askRevision"), () => {
        const key = "new-chat:" + project.id;
        if (!store.drafts.get(key)?.trim()) store.drafts.set(key, t("revisionDraft", {id: item.task_id}) + " — ");
        store.revisionProject = project.id;
        location.hash = "#/chat?" + new URLSearchParams({workspace: project.id});
      })));
}

export function mountProjects(ctx) {
  let tab = "jobs";
  let projects = [];
  let revision = "";
  let renderVersion = 0;
  let selectedProject;
  let displayedProviders = "";
  let draftProject = store.projectId;
  let deliveryRevision;
  let deliveries = [];
  let active = false;
  const error = errorBox();
  const refreshError = errorBox();
  const list = h("div", {class: "stack"});
  const select = h("select", {onchange: () => {
    store.projectId = select.value;
    active = false;
    restoreDraft(store.projectId);
    resetRunOptions();
    syncUncertain();
    void refresh();
  }});
  const add = primary(t("addProject"), () => addProject(ctx, projects.length > 0));
  const deliveryCount = h("span", {class: "pill neutral", hidden: true});
  const tabs = h("div", {class: "row tab-actions"}, ["jobs", "deliverables"].map(name =>
    button([t(name), name === "deliverables" && deliveryCount], event => {
      tab = name;
      for (const item of tabs.children) item.setAttribute("aria-pressed", String(item === event.currentTarget));
      void refresh();
    }, {"aria-pressed": String(name === tab)})));
  const scope = h("select", {onchange: () => { warning.hidden = scope.value === "read_only"; }},
    h("option", {value: "read_only"}, t("readOnly")), h("option", {value: "workspace_write"}, t("write")));
  const warning = h("p", {class: "pill warn", hidden: true}, t("writeHint"));
  const queueLink = h("a", {href: "#/jobs"}, t("navJobs"));
  const uncertain = h("div", {class: "stack tight", hidden: true},
    h("p", {class: "warn"}, t("projectSubmissionUncertain")),
    h("div", {class: "row"}, queueLink, button(t("projectSubmissionRecover"), () => {
      const project = store.projectId;
      if (!activeProjectSubmissions.has(project)) markProjectSubmission(project, false);
      syncUncertain();
    })));
  const draftKey = project => "project:" + project;
  const prompt = h("textarea", {required: true, oninput: () => {
    store.drafts.set(draftKey(draftProject), prompt.value);
  }});
  const {counter, update: countPrompt} = promptCounter(prompt, "project-prompt-count", 2000);
  function restoreDraft(project) {
    draftProject = project;
    prompt.value = store.drafts.get(draftKey(project)) || "";
    countPrompt();
  }
  restoreDraft(draftProject);
  const provider = h("select", null);
  const model = h("input", {maxlength: 128});
  const effort = h("input", {maxlength: 128});
  const priority = h("select", {value: "normal"}, ["low", "normal", "critical"].map(value =>
    h("option", {value}, t("priority_" + value))));
  function resetRunOptions() {
    scope.value = "read_only";
    warning.hidden = true;
    provider.value = model.value = effort.value = "";
    priority.value = "normal";
  }
  const options = () => Object.fromEntries(Object.entries({model: model.value.trim(), effort: effort.value.trim()})
    .filter(([, value]) => value));
  const submit = primary(t("assign"), null, {type: "submit"});
  let projectWritable = false;
  function syncUncertain() {
    const project = store.projectId;
    const pending = projectSubmissionUnconfirmed(project);
    const busy = activeProjectSubmissions.has(project);
    uncertain.hidden = !pending || busy;
    queueLink.href = "#/jobs?" + new URLSearchParams({project});
    submit.disabled = !projectWritable || pending || busy;
  }
  const form = h("form", {class: "card", hidden: true, onsubmit: event => {
    event.preventDefault();
    const text = prompt.value.trim();
    const project = store.projectId;
    if (submit.disabled || !text || !project || !prompt.checkValidity()) return;
    const body = {project_id: project, prompt: text, scope: scope.value,
      ...(provider.value && {provider: provider.value}), ...(priority.value !== "normal" && {priority: priority.value}),
      ...options()};
    void run(submit, error, async () => {
      activeProjectSubmissions.add(project);
      markProjectSubmission(project, true);
      try {
        const receipt = await post("/api/jobs", body);
        if (!receipt.id || receipt.status !== "queued") throw new Error(t("error"));
        markProjectSubmission(project, false);
      } catch (problem) {
        if (projectSubmissionWasRefused(problem)) markProjectSubmission(project, false);
        throw problem;
      } finally {
        activeProjectSubmissions.delete(project);
        if (draftProject === project) resetRunOptions();
      }
      if (ctx.sessionSignal.aborted) return;
      if (store.drafts.get(draftKey(project))?.trim() === text) {
        store.drafts.delete(draftKey(project));
        if (draftProject === project) restoreDraft(project);
      }
      ctx.toast(t("queued"));
      await refresh();
    }).finally(syncUncertain);
  }}, field(t("assignment"), prompt), counter, field(t("scope"), scope), warning, uncertain,
  h("details", null, h("summary", null, t("runOptions")), h("div", {class: "stack tight"},
    field(t("selectedProvider"), provider), field(t("adapterField_model"), model),
    field(t("runEffort"), effort), h("p", {class: "muted"}, t("runEffortNote")), field(t("runPriority"), priority))),
  h("div", {class: "row"}, submit, locale.mode === "expert" && button(t("routeExplain"), () => inspect(ctx, "routeExplain",
    () => post(pathFor(store.projectId) + "/route-explain", {
      mode: scope.value === "workspace_write" ? "team" : "solo", scope: scope.value, prompt: prompt.value, ...options(),
    }),
    data => routingResult(ctx, data)))));
  syncUncertain();
  const selection = field(t("project"), select);
  const tools = h("div", {class: "row"});
  const advanced = h("details", null, h("summary", null, t("advanced")), tools);
  const projectTools = h("div", {class: "row"});
  projectTools.append(locale.mode === "expert" ? tools : advanced);
  ctx.stage.append(h("section", {class: "view"}, h("header", {class: "row between"}, h("h1", null, t("projects")), add),
    selection, projectTools, tabs, refreshError, error, list, form));

  async function refresh(panelState) {
    const current = ++renderVersion;
    const view = tab;
    try {
      const data = await get("/api/projects");
      if (current !== renderVersion || ctx.signal.aborted) return;
      projects = data.projects;
      store.projectId = projects.some(project => project.id === store.projectId) ? store.projectId : projects[0]?.id || "";
      const project = store.projectId;
      if (draftProject !== project) {
        restoreDraft(project);
        resetRunOptions();
      }
      advanced.hidden = !project;
      const currentProject = projects.find(item => item.id === project);
      const providerState = JSON.stringify([project, currentProject?.providers.map(id => providerLabel(ctx, id))]);
      if (displayedProviders !== providerState) {
        displayedProviders = providerState;
        provider.replaceChildren(h("option", {value: ""}, t("automatic")),
          ...(currentProject?.providers ?? []).map(value => h("option", {value}, providerLabel(ctx, value))));
      }
      const options = projects.map(item => [item.id, item.name]);
      if (JSON.stringify(options) !== JSON.stringify([...select.options].map(item => [item.value, item.textContent]))) {
        select.replaceChildren(...options.map(([value, name]) => h("option", {value}, name)));
      }
      select.value = project;
      selection.hidden = tabs.hidden = !project;
      form.hidden = !project || view !== "jobs";
      projectWritable = Boolean(currentProject && currentProject.writable !== false);
      syncUncertain();
      if (selectedProject !== JSON.stringify([currentProject, view])) {
        selectedProject = JSON.stringify([currentProject, view]);
        tools.replaceChildren(...(currentProject ? [
          h("a", {class: "button", href: "#/chat?" + new URLSearchParams({project})}, t("workInProject")),
          h("a", {class: "button", href: "#/jobs?" + new URLSearchParams({project})}, t("projectJobs")),
          button(t("fleets"), () => fleets(ctx, project)),
          button(t("projectSettings"), () => projectSettings(ctx, currentProject)),
          button(t("guardian"), () => inspect(ctx, "guardian", () => get(pathFor(project) + "/guardian"), report =>
            h("div", {class: "stack tight"}, h("p", null, t("guardian_" + report.status)), reportDetails(report)))),
          button(t("manualHandover"), () => handover(ctx, currentProject, currentProject.writable !== false)),
          button(t("artifacts"), () => artifacts(ctx, project)),
          button(t("mediaExtract"), () => mediaExtract(ctx, currentProject)),
          ...(view === "deliverables" ? [button(t("comparePatches"), () => compare(ctx, currentProject),
            {disabled: currentProject.writable === false})] : []),
        ] : []));
      }
      if (!project) {
        showError(refreshError, null);
        deliveryRevision = null;
        deliveryCount.hidden = true;
        deliveries = [];
        active = false;
        list.replaceChildren(empty(t("noProjects")));
        return false;
      }
      const state = await get(pathFor(project) + (view === "deliverables" ? "/deliverables" : ""));
      if (current !== renderVersion || ctx.signal.aborted) return active;
      let deliveryError = null;
      if (view === "deliverables") {
        deliveries = state.deliverables;
        deliveryRevision = null;
        if (active) {
          const jobs = await get(pathFor(project));
          if (current !== renderVersion || ctx.signal.aborted) return active;
          active = jobs.jobs.some(job => jobGroup(job) === "active");
        }
      } else {
        const nextDelivery = JSON.stringify([project, state.jobs.map(job => [job.id, job.status, job.updated_at])]);
        if (!panelState || nextDelivery !== deliveryRevision) {
          const response = await get(pathFor(project) + "/deliverables").catch(problem => ({problem}));
          if (current !== renderVersion || ctx.signal.aborted) return active;
          if (!response.problem) {
            deliveries = response.deliverables;
            deliveryRevision = nextDelivery;
          } else {
            if (response.problem.name !== "AbortError") deliveryError = response.problem;
            if (deliveryRevision !== nextDelivery) deliveries = [];
          }
        }
        active = state.jobs.some(job => jobGroup(job) === "active");
      }
      showError(refreshError, deliveryError);
      deliveryCount.hidden = !deliveries.length;
      deliveryCount.textContent = deliveries.length;
      const next = JSON.stringify([view, project, currentProject?.name, state.writable, state.jobs, deliveries]);
      if (revision === next) return active;
      revision = next;
      if (view === "deliverables") {
        list.replaceChildren(...(deliveries.length ? deliveries.map(item => deliverable(ctx, currentProject, item))
          : [empty(t("noResults"))]));
      } else {
        const byTask = new Map(deliveries.map(item => [item.task_id, item]));
        list.replaceChildren(...["active", "waiting", "failed", "done"].map(group => {
          const jobs = state.jobs.filter(job => jobGroup(job) === group);
          return h("section", {class: "stack tight"}, h("h2", null, t(group), " · ", jobs.length),
            jobs.length ? jobs.map(job => jobCard(ctx, currentProject, job, state.writable !== false,
              deliveryForJob(job, byTask)))
              : h("p", {class: "muted"}, t("noResults")));
        }));
      }
      return active;
    } catch (problem) {
      if (!ctx.signal.aborted && current === renderVersion && problem.name !== "AbortError") showError(refreshError, problem);
      return active;
    }
  }
  return {refresh, revision: () => revision};
}
