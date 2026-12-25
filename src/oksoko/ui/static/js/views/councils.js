import {get, post} from "../api.js";
import {button, errorBox, field, h, pill, primary, showDialog, showError} from "../dom.js";
import {locale, t} from "../i18n.js";

const text = (en, tr) => locale.lang === "tr" ? tr : en;
const labels = {
  accepted: () => text("Accepted", "Kabul"),
  merged: () => text("Merged", "Birleştirme"),
  rejected: () => text("Rejected", "Ret"),
  unresolved: () => text("Open", "Açık"),
  split: () => text("Split", "Bölündü"),
};
const display = value => Object.hasOwn(labels, value) ? labels[value]() : t("unknown");
const stagesTr = {
  pending: "bekliyor", valid: "geçerli", incomplete: "eksik", stale: "güncel değil",
  accepted: "kabul", rejected: "ret", unresolved: "açık",
};
const stage = value => locale.lang === "tr" && Object.hasOwn(stagesTr, value) ? stagesTr[value] : value;

export const councilActive = council => ["running", "active", "locked"].includes(council.status);

export function councilResult(council) {
  if (councilActive(council)) return text("In progress", "Sürüyor");
  return council.complete === true ? text("Complete result", "Tam sonuç") : text("Partial result", "Kısmi sonuç");
}

export function councilStatus(council) {
  const audit = stage(council.audit_status) || (council.outcome?.audit_complete === true ? text("Complete", "Tamamlandı")
    : council.outcome?.audit_complete === false ? text("Pending", "Bekliyor") : t("unknown"));
  return [
    text("Synthesis", "Sentez") + " · " + (stage(council.synthesis_status) || t("unknown")),
    council.fix && text("Audit", "Denetim") + " · " + audit,
  ].filter(Boolean).join(" · ");
}

export function currentSynthesis(council) {
  return ["completed", "needs_review"].includes(council.status)
    && ["valid", "incomplete"].includes(council.synthesis_status)
    && Number.isSafeInteger(council.resolution_revision) && council.resolution_revision >= 0;
}

export function pendingFindings(council, writable) {
  const decisions = council.decisions;
  if (!writable || !currentSynthesis(council) || council.outcome?.execution_complete !== true
      || Object.keys(decisions?.split_issues ?? {}).length) return [];
  const missing = decisions?.missing_findings;
  return Object.entries(decisions?.findings ?? {}).filter(([key, finding]) =>
    finding?.disposition === "unresolved" && finding.delivered === true
    && !missing?.not_delivered?.includes(key) && !missing?.unaddressed?.includes(key)
  ).map(([key]) => key);
}

export async function openCouncil(ctx, project, id, container, current) {
  const endpoint = "/api/projects/" + encodeURIComponent(project.id) + "/councils/" + encodeURIComponent(id);
  const visible = () => current() && !ctx.signal.aborted;
  const error = errorBox();
  const detail = h("div", {class: "stack"});
  const writable = project.writable === true;
  let unresolvedOnly = false;

  async function load() {
    const result = await get(endpoint);
    if (visible()) render(result);
  }

  function change(council, key, finding, splitting) {
    const problem = errorBox();
    const action = h("select", null, [
      ["accept", text("Accept", "Kabul et")],
      ["reject", text("Reject", "Reddet")],
      ["merge", text("Merge", "Birleştir")],
    ].map(([value, label]) => h("option", {value}, label)));
    const target = h("select", null, h("option", {value: ""}, text("Choose target", "Hedef seçin")),
      Object.entries(council.decisions.findings).filter(([targetId, entry]) =>
        key !== targetId && ["accepted", "merged"].includes(entry.disposition))
        .map(([targetId]) => h("option", {value: targetId}, targetId)));
    const targetField = field(text("Merge target", "Birleştirme hedefi"), target);
    targetField.hidden = true;
    const rationale = h("textarea", {rows: 2, maxlength: 2000});
    const spans = h("input", {required: splitting, maxlength: 800, placeholder: "0:120, 120:240"});
    const confirm = primary(t("confirm"), null, {type: "submit"});
    action.addEventListener("change", () => {
      targetField.hidden = action.value !== "merge";
      target.required = !targetField.hidden;
      rationale.required = action.value === "reject" || Boolean(finding.dissent?.length);
    });
    if (!splitting) rationale.required = Boolean(finding.dissent?.length);
    const form = h("form", {class: "stack", onsubmit: async event => {
      event.preventDefault();
      if (confirm.disabled || !visible()) return;
      confirm.disabled = true;
      showError(problem, null);
      const data = {
        expected_revision: council.resolution_revision, confirm: true,
        ...(rationale.value.trim() && {rationale: rationale.value.trim()}),
        ...(splitting ? {spans: spans.value.split(",").map(value => value.trim()).filter(Boolean)} : {
          action: action.value, ...(action.value === "merge" && {target: target.value}),
        }),
      };
      try {
        const result = await post(endpoint + "/findings/" + encodeURIComponent(key) + (splitting ? "/split" : "/resolve"), data);
        dialog.close();
        if (visible()) render(result);
      } catch (failure) {
        if (!visible()) return;
        if (failure.status === 409 && failure.code === "stale_revision") {
          dialog.close();
          showError(error, new Error(text("The council changed. Review the latest decision before trying again.",
            "Konsül değişti. Yeniden karar vermeden önce güncel kaydı inceleyin.")));
          await load().catch(problem => showError(error, problem));
        } else {
          showError(problem, failure);
        }
      } finally {
        confirm.disabled = false;
      }
    }}, h("p", {class: "wrap"}, project.name, " · ", key),
    splitting ? field(text("Source byte ranges", "Kaynak bayt aralıkları"), spans) : field(text("Decision", "Karar"), action),
    splitting && Array.isArray(finding.span) && h("p", {class: "muted"}, finding.span.join(":")),
    !splitting && targetField, field(text("Rationale", "Gerekçe"), rationale), problem, confirm);
    const dialog = showDialog(splitting ? text("Split finding", "Bulguyu böl") : text("Resolve finding", "Bulguyu karara bağla"), form);
  }

  function render(council) {
    const decisionRows = Object.entries(council.decisions.findings);
    const counts = new Map(Object.keys(labels).map(value => [value, 0]));
    for (const [, finding] of decisionRows) {
      if (counts.has(finding.disposition)) counts.set(finding.disposition, counts.get(finding.disposition) + 1);
    }
    const resolved = (counts.get("accepted") ?? 0) + (counts.get("merged") ?? 0)
      + (counts.get("rejected") ?? 0) + (counts.get("split") ?? 0);
    const pending = new Set(pendingFindings(council, writable && council.project_id === project.id && council.council_id === id));
    const outcome = council.outcome;
    const gaps = [
      outcome.participation_complete === false && text("Participation incomplete", "Katılım eksik"),
      outcome.coverage_complete === false && text("Coverage incomplete", "Kapsam eksik"),
      outcome.decisions_complete === false && text("Decisions incomplete", "Kararlar eksik"),
    ].filter(Boolean);
    const evidence = Object.entries(council.evidence.rounds);
    detail.replaceChildren(h("header", {class: "stack tight"},
      h("p", {class: "muted"}, project.name),
      h("h1", null, text("Project council", "Proje konsülü")),
      pill(councilResult(council), councilActive(council) ? "info" : council.complete ? "ok" : "warn"),
      h("p", {class: "muted wrap"}, councilStatus(council)),
      !councilActive(council) && gaps.length > 0 && h("p", {class: "muted wrap"}, gaps.join(" · ")),
      pending.size > 0 && pill(text("Pending decisions", "Bekleyen kararlar") + " · " + pending.size, "warn"),
      council.brief && h("p", {class: "wrap"}, council.brief),
      decisionRows.length > 0 && h("p", null,
        text(`${resolved}/${decisionRows.length} findings decided`, `${resolved}/${decisionRows.length} bulgu karara bağlandı`),
        " · ", [...counts].filter(([key, count]) => key !== "split" || count).map(([key, count]) =>
          `${count} ${display(key)}`).join(" · ")),
      h("p", {class: "muted"}, text("Decisions record the council’s assessment. Verify findings before acting on them.",
        "Kararlar konsülün değerlendirmesini gösterir. İşlemden önce bulguları doğrulayın."))),
      ...evidence.map(([round, evidence]) => h("details", {class: "card"},
        h("summary", null, text(`Round ${round} · ${evidence.reports.length} reports`, `${round}. tur · ${evidence.reports.length} rapor`)),
        h("ul", null, evidence.members.map(member => h("li", {class: "wrap"},
          [member.provider, member.status, member.code].filter(Boolean).join(" · ")))))),
      council.evidence.incomplete_reports.length > 0 && h("p", {class: "error wrap"},
        text("Incomplete reports", "Eksik raporlar"), " · ", council.evidence.incomplete_reports.join(", ")),
      button(unresolvedOnly ? text("Show all findings", "Tüm bulguları göster") : text("Show open findings", "Açık bulguları göster"),
        () => { unresolvedOnly = !unresolvedOnly; render(council); }),
      ...decisionRows.filter(([, finding]) => !unresolvedOnly || finding.disposition === "unresolved").map(([key, finding]) =>
        h("article", {class: "card stack tight"}, h("div", {class: "row between"}, h("h2", {class: "wrap"}, key),
          pill(display(finding.disposition), finding.disposition === "unresolved" ? "warn" : "neutral")),
          finding.description && h("p", {class: "wrap"}, finding.description),
          [finding.location, finding.severity, finding.target, finding.decision_issue].some(Boolean) &&
            h("p", {class: "muted wrap"}, [finding.location, finding.severity, finding.target, finding.decision_issue].filter(Boolean).join(" · ")),
          finding.rationale && h("p", {class: "wrap"}, finding.rationale),
          pending.has(key) && h("div", {class: "row"},
            button(text("Resolve finding", "Bulguyu karara bağla"), () => change(council, key, finding, false)),
            Array.isArray(finding.span) && button(text("Split finding", "Bulguyu böl"), () => change(council, key, finding, true))))),
      council.decisions.history.length > 0 && h("details", {class: "card"},
        h("summary", null, text("Decision history", "Karar geçmişi")),
        h("ul", null, council.decisions.history.map(row => h("li", {class: "wrap"},
          [row.revision, row.timestamp, row.id, row.action, row.rationale].filter(Boolean).join(" · "))))));
  }

  container.replaceChildren(error, detail);
  await load();
}
