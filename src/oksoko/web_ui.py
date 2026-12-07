"""Packaged browser assets for the standard-library panel."""

from oksoko.panel_i18n import UPDATE_CSS, localize_html

HTML = localize_html("""<!doctype html>
<html lang="tr">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title data-i18n="panel.projects_title">{{panel.projects_title}}</title>
  <link rel="stylesheet" href="/theme.css">
  <link rel="stylesheet" href="/panel.css">
  <script src="/panel-i18n.js" defer></script>
  <script src="/work-attribution.js" defer></script>
  <script src="/panel.js" defer></script>
</head>
<body>
  <header><h1>Oksoko</h1><a href="/"><span data-i18n="panel.back_to_chat">{{panel.back_to_chat}}</span></a><button id="lock" type="button" hidden data-i18n="panel.lock">{{panel.lock}}</button></header>
  <main>
    <form id="unlock">
      <label for="key" data-i18n="panel.access_key">{{panel.access_key}}</label>
      <p data-i18n="panel.access_help">{{panel.access_help}}</p>
      <input id="key" type="password" required maxlength="64" autocomplete="off" spellcheck="false">
      <button data-i18n="panel.open_panel">{{panel.open_panel}}</button>
    </form>
    <p id="notice" role="status"></p>
    <div id="panel" hidden>
      <section>{preferences}</section>
      <section aria-labelledby="setup-title">
        <h2 id="setup-title" data-i18n="setup.title">{{setup.title}}</h2>
        <p id="setup-summary"></p>
        <ol>
          <li id="setup-system"></li>
          <li>
            <span data-i18n="setup.providers">{{setup.providers}}</span>
            <ul id="setup-providers"></ul>
            <button id="setup-verify" type="button" disabled data-i18n="setup.check_providers">{{setup.check_providers}}</button>
          </li>
          <li>
            <span id="setup-workspace"></span>
            <form id="setup-workspace-form" hidden>
              <label for="setup-folder" data-i18n="setup.folder">{{setup.folder}}</label>
              <input id="setup-folder" required maxlength="1024" autocomplete="off" spellcheck="false" aria-describedby="setup-folder-help">
              <p id="setup-folder-help" data-i18n="setup.folder_help">{{setup.folder_help}}</p>
              <label for="setup-type" data-i18n="setup.workspace_type">{{setup.workspace_type}}</label>
              <select id="setup-type"></select>
              <button data-i18n="setup.create_workspace">{{setup.create_workspace}}</button>
            </form>
          </li>
        </ol>
        <p id="setup-message" role="status"></p>
      </section>
      <section aria-labelledby="telegram-title">
        <h2 id="telegram-title" data-i18n="setup.telegram_title">{{setup.telegram_title}}</h2>
        <p id="telegram-configured"></p>
        <p id="telegram-notice" data-i18n="setup.telegram_notice">{{setup.telegram_notice}}</p>
        <form id="telegram-setup" aria-describedby="telegram-notice">
          <ol>
            <li>
              <label for="telegram-token" data-i18n="setup.telegram_token">{{setup.telegram_token}}</label>
              <p data-i18n="setup.telegram_token_help">{{setup.telegram_token_help}}</p>
              <input id="telegram-token" type="password" required maxlength="85" autocomplete="off" spellcheck="false">
            </li>
            <li>
              <label for="telegram-users" data-i18n="setup.telegram_users">{{setup.telegram_users}}</label>
              <p data-i18n="setup.telegram_users_help">{{setup.telegram_users_help}}</p>
              <input id="telegram-users" required maxlength="4096" autocomplete="off" spellcheck="false">
            </li>
            <li>
              <button id="telegram-check" type="button" disabled data-i18n="setup.telegram_check">{{setup.telegram_check}}</button>
            </li>
            <li id="telegram-confirm" hidden>
              <label><input id="telegram-acknowledge" type="checkbox"> <span data-i18n="setup.telegram_acknowledge">{{setup.telegram_acknowledge}}</span></label>
              <button id="telegram-save" disabled data-i18n="setup.telegram_save">{{setup.telegram_save}}</button>
            </li>
          </ol>
        </form>
        <p id="telegram-message" role="status"></p>
      </section>
      <section>
        <label for="projects" data-i18n="panel.project">{{panel.project}}</label>
        <select id="projects" aria-describedby="project-path"></select>
        <p id="project-path"></p>
        <form id="queue" hidden>
          <div data-expert hidden>
            <label for="provider" data-i18n="panel.starting_agent">{{panel.starting_agent}}</label>
            <select id="provider"></select>
            <div id="ollama-controls">
              <button id="ollama-discover" type="button" data-i18n="setup.ollama_discover">{{setup.ollama_discover}}</button>
              <div id="ollama-selection" hidden>
                <label for="ollama-model" data-i18n="setup.ollama_model">{{setup.ollama_model}}</label>
                <select id="ollama-model"></select>
              </div>
              <p id="ollama-message" role="status"></p>
            </div>
          </div>
          <fieldset id="scope">
            <legend data-i18n="panel.job_kind">{{panel.job_kind}}</legend>
            <label><input type="radio" name="scope" value="read_only" checked> <span data-i18n="panel.read_only_job">{{panel.read_only_job}}</span></label>
            <label><input type="radio" name="scope" value="workspace_write"> <span data-i18n="panel.write_job">{{panel.write_job}}</span></label>
          </fieldset>
          <textarea id="prompt" required maxlength="2000" rows="4" aria-labelledby="scope" data-i18n-placeholder="panel.project_prompt" placeholder="{{panel.project_prompt}}"></textarea>
          <button id="submit" data-i18n="panel.queue_job">{{panel.queue_job}}</button>
          <p id="read-help" data-i18n="panel.queue_help">{{panel.queue_help}}</p>
          <p id="write-help" hidden data-i18n="panel.write_help">{{panel.write_help}}</p>
          <p id="queue-message" role="status"></p>
        </form>
      </section>
      <section aria-labelledby="jobs-title">
        <h2 id="jobs-title"><span data-i18n="panel.project_jobs">{{panel.project_jobs}}</span></h2>
        <p id="queue-state"></p>
        <div id="jobs"></div>
      </section>
      <section id="deliverables-section" aria-labelledby="deliverables-title" hidden>
        <h2 id="deliverables-title"><span data-i18n="panel.deliverables">{{panel.deliverables}}</span></h2>
        <p id="deliverable-message" role="status"></p>
        <div id="deliverables"></div>
      </section>
      <section aria-labelledby="quota-title" data-expert hidden>
        <div class="quota-heading">
          <h2 id="quota-title"><span data-i18n="panel.quotas">{{panel.quotas}}</span></h2>
          <button id="quota-refresh" type="button" data-i18n="panel.update">{{panel.update}}</button>
        </div>
        <p id="quota-status">{{panel.last_observations}}</p>
        <p id="quota-message" role="status"></p>
        <ul id="quotas"></ul>
        <div id="project-expert"></div>
      </section>
    </div>
  </main>
  {update_dialog}
</body>
</html>
""")

CSS = b"""
:root { font: 16px/1.5 system-ui, sans-serif; background: var(--paper); color: var(--ink); }
* { box-sizing: border-box; }
body { margin: 0; }
header, main { width: min(100% - 2rem, 48rem); margin: auto; }
header, .quota-heading { display: flex; align-items: center; justify-content: space-between; gap: .65rem; }
header { border-bottom: 1px solid var(--rule); }
h1 { color: var(--accent); letter-spacing: -.04em; }
a { color: var(--accent); text-underline-offset: .2em; }
h2 { margin: 0 0 .5rem; font-size: 1.15rem; }
section, #unlock { margin: 1rem 0; padding: clamp(.9rem, 4vw, 1.4rem); background: var(--surface); border: 1px solid var(--rule); border-radius: .7rem; }
label { display: block; font-weight: 650; }
input, textarea, select, button { font: inherit; border-radius: .4rem; padding: .5rem .7rem; border: 1px solid var(--muted); }
input, textarea, select { display: block; width: 100%; margin: .45rem 0 .75rem; background: var(--paper); color: inherit; }
textarea { resize: vertical; }
button { background: var(--accent); color: var(--on-accent); font-weight: 650; cursor: pointer; }
#lock { background: transparent; color: var(--accent); }
button:disabled { opacity: .6; cursor: wait; }
#telegram-acknowledge { display: inline; width: auto; }
#setup-workspace-form, #setup-verify { margin-top: .5rem; }
:focus-visible { outline: 2px solid var(--focus); outline-offset: 2px; }
p { margin: .5rem 0; color: var(--muted); }
#notice, #queue-message, #quota-message { color: var(--attention); }
#notice:empty, #queue-message:empty, #queue-state:empty, #quota-message:empty { display: none; }
.quota-heading h2 { margin: 0; }
#project-path { margin-bottom: 1rem; overflow-wrap: anywhere; }
summary { cursor: pointer; overflow-wrap: anywhere; }
details { border-top: 1px solid var(--rule); padding: .65rem 0; }
.status { color: var(--accent); font-weight: 650; margin-right: .45rem; }
pre { margin: .5rem 0; padding: .75rem; white-space: pre-wrap; overflow-wrap: anywhere; background: var(--paper); border-radius: .3rem; }
ul { margin: .5rem 0; padding-left: 1.2rem; overflow-wrap: anywhere; }
fieldset { border: 0; margin: .45rem 0 0; padding: 0; display: flex; flex-wrap: wrap; gap: .4rem 1.2rem; }
legend { font-weight: 650; padding: 0; margin-bottom: .3rem; }
fieldset label { font-weight: 500; display: flex; align-items: center; gap: .4rem; }
fieldset input { width: auto; margin: 0; }
.badge { color: var(--attention); font-size: .85em; margin-left: .45rem; }
.diff { overflow-x: auto; white-space: pre; }
.diff div { white-space: pre-wrap; }
.diff-add { color: var(--accent); }
.diff-del { color: var(--attention); }
.diff-hunk, .diff-meta { font-weight: 650; }
#deliverable-message { color: var(--attention); }
#deliverable-message:empty { display: none; }
"""

JS = """
'use strict';
const element = id => document.getElementById(id);
const unlock = element('unlock');
const key = element('key');
const lock = element('lock');
const panel = element('panel');
const notice = element('notice');
const projects = element('projects');
const queue = element('queue');
const provider = element('provider');
const prompt = element('prompt');
const submit = element('submit');
const jobs = element('jobs');
const quotas = element('quotas');
const quotaRefresh = element('quota-refresh');
const quotaMessage = element('quota-message');
const queueMessage = element('queue-message');
const deliverables = element('deliverables');
const deliverableMessage = element('deliverable-message');
const scopeInputs = Array.from(document.querySelectorAll('input[name="scope"]'));
let deliveryKey = null;
const active = new Set(['starting', 'leased', 'running']);
const waiting = new Set(['queued', 'pending', 'paused_quota', 'blocked', 'needs_review']);
let token = '';
const storageKey = 'oksoko.access_key';

function storedKey(value) {
  try {
    if (value === undefined) return sessionStorage.getItem(storageKey) || '';
    if (value) sessionStorage.setItem(storageKey, value);
    else sessionStorage.removeItem(storageKey);
  } catch {
    return '';
  }
  return '';
}
let catalog = [];
let generation = 0;
let previousState = '';
let renderedState = null;
let timer;

function node(tag, text, className) {
  const item = document.createElement(tag);
  item.textContent = text;
  if (className) item.className = className;
  return item;
}

async function request(path, job) {
  const target = new URL(path, location.href);
  if (target.origin !== location.origin) throw new Error(t('error.target'));
  const headers = {Authorization: 'Bearer ' + token, ...panelLocale.headers()};
  // CORS mode keeps Origin on same-origin POST requests with no-referrer.
  const options = {headers, credentials: 'omit', cache: 'no-store', redirect: 'error', mode: 'cors'};
  if (job !== undefined) {
    headers['Content-Type'] = 'application/json';
    Object.assign(options, {method: 'POST', body: JSON.stringify(job)});
  }
  let response;
  try {
    response = await fetch(target, options);
  } catch {
    throw new Error(t('error.unreachable'));
  }
  const value = await response.json().catch(() => null);
  if (!response.ok || !value) {
    throw new Error(value?.error || t('error.action'));
  }
  return value;
}

let wizardSession = 0;
let setupState;
let telegramState;
const workspaceForm = element('setup-workspace-form');
const verifySetup = element('setup-verify');
const telegramForm = element('telegram-setup');
const telegramToken = element('telegram-token');
const telegramUsers = element('telegram-users');
const telegramConfirm = element('telegram-confirm');
const telegramAcknowledged = element('telegram-acknowledge');
const telegramCheck = element('telegram-check');
const telegramSave = element('telegram-save');

function renderWizards() {
  if (setupState) {
    element('setup-summary').textContent = t(setupState.ready ? 'setup.ready' : 'setup.pending');
    element('setup-system').textContent = t(setupState.steps.system ? 'setup.system_ready' : 'setup.system_pending', {
      platform: setupState.system.platform, version: setupState.system.python_version,
    });
    element('setup-providers').replaceChildren(...setupState.providers.map(provider => {
      const name = provider.id === provider.kind || provider.id === 'ollama'
        ? t('setup.provider.' + provider.kind)
        : t('setup.provider.' + provider.kind) + ' (' + provider.id + ')';
      return node('li', t('setup.provider_status', {name, status: t('setup.status.' + provider.state)}));
    }));
    element('setup-workspace').textContent = t(setupState.steps.workspace ? 'setup.workspace_ready' : 'setup.workspace_pending');
    workspaceForm.hidden = setupState.steps.workspace || !setupState.workspace_available;
    const types = element('setup-type');
    const selection = types.value;
    types.replaceChildren(...setupState.workspace_types.map(kind => new Option(t('setup.workspace.' + kind), kind)));
    if (selection) types.value = selection;
  }
  if (telegramState) {
    element('telegram-configured').textContent = t(telegramState.configured ? 'setup.telegram_ready' : 'setup.telegram_pending');
  }
}

async function loadWizard(path, message, apply) {
  const current = wizardSession;
  try {
    const state = await request(path);
    if (current === wizardSession) {
      apply(state);
      renderWizards();
    }
  } catch (error) {
    if (current === wizardSession) element(message).textContent = error.message;
  }
}

verifySetup.addEventListener('click', async () => {
  const current = wizardSession;
  const message = element('setup-message');
  verifySetup.disabled = true;
  message.textContent = t('setup.checking_providers');
  try {
    const status = await request('/api/setup/status');
    if (current !== wizardSession) return;
    const providers = status.providers.filter(provider => provider.detected && provider.checkable).map(provider => provider.id);
    const checked = providers.length ? await request('/api/setup/providers', {providers}) : status;
    if (current !== wizardSession) return;
    setupState = checked;
    renderWizards();
    message.textContent = setupState.verification_timed_out ? t('setup.provider_timeout') : '';
  } catch (error) {
    if (current === wizardSession) message.textContent = error.message;
  } finally {
    if (current === wizardSession) verifySetup.disabled = false;
  }
});

workspaceForm.addEventListener('submit', async event => {
  event.preventDefault();
  const current = wizardSession;
  const button = workspaceForm.querySelector('button');
  const message = element('setup-message');
  button.disabled = true;
  try {
    const result = await request('/api/setup/workspace', {
      folder: element('setup-folder').value.trim(), workspace_type: element('setup-type').value,
    });
    if (current !== wizardSession) return;
    const [{projects: updated}, state] = await Promise.all([request('/api/projects'), request('/api/setup/status')]);
    if (current !== wizardSession) return;
    setupState = state;
    renderWizards();
    setProjects(updated, result.workspace.id);
    message.textContent = '';
  } catch (error) {
    if (current === wizardSession) message.textContent = error.message;
  } finally {
    if (current === wizardSession) button.disabled = false;
  }
});

function resetTelegramConfirmation() {
  telegramConfirm.hidden = true;
  telegramAcknowledged.checked = false;
  telegramSave.disabled = true;
}

telegramForm.addEventListener('input', event => {
  if (event.target === telegramAcknowledged) {
    telegramSave.disabled = !telegramAcknowledged.checked;
  } else {
    resetTelegramConfirmation();
    element('telegram-message').textContent = '';
  }
});

async function submitTelegram(save) {
  if (telegramCheck.disabled || !telegramForm.reportValidity()
      || (save && (telegramConfirm.hidden || !telegramAcknowledged.checked))) return;
  const current = wizardSession;
  const message = element('telegram-message');
  const ids = telegramUsers.value.trim().split(/[\\s,]+/);
  if (!ids.every(id => /^[0-9]+$/.test(id) && Number(id) > 0 && Number(id) < 2 ** 52)) {
    message.textContent = t('error.setup_telegram_users');
    return;
  }
  const body = {token: telegramToken.value, allowed_user_ids: ids.map(Number)};
  if (save) body.acknowledged = true;
  telegramCheck.disabled = telegramSave.disabled = true;
  telegramToken.readOnly = telegramUsers.readOnly = telegramAcknowledged.disabled = true;
  message.textContent = t(save ? 'setup.telegram_saving' : 'setup.telegram_checking');
  try {
    const state = await request('/api/setup/telegram/' + (save ? 'save' : 'check'), body);
    if (current !== wizardSession) return;
    telegramState = state;
    renderWizards();
    resetTelegramConfirmation();
    if (save) telegramForm.reset();
    else {
      telegramConfirm.hidden = false;
      telegramAcknowledged.disabled = false;
      telegramAcknowledged.focus();
    }
    message.textContent = t(save ? 'setup.telegram_saved' : 'setup.telegram_connected');
  } catch (error) {
    if (current === wizardSession) {
      resetTelegramConfirmation();
      message.textContent = error.message;
    }
  } finally {
    if (current === wizardSession) {
      telegramToken.readOnly = telegramUsers.readOnly = telegramAcknowledged.disabled = telegramCheck.disabled = false;
    }
  }
}

telegramCheck.addEventListener('click', () => void submitTelegram(false));
telegramForm.addEventListener('submit', event => {
  event.preventDefault();
  void submitTelegram(!telegramConfirm.hidden);
});

function localDate(value) {
  const time = value ? Date.parse(value) : NaN;
  return Number.isNaN(time) ? '' : panelLocale.date(time);
}

function render(state) {
  const encoded = JSON.stringify(state);
  if (encoded === previousState) return;
  previousState = encoded;
  renderedState = state;
  const opened = new Set(Array.from(jobs.querySelectorAll('details[open][data-id]'), row => row.dataset.id));
  const openedAttribution = new Set(Array.from(
    jobs.querySelectorAll('details.work-attribution[open]'), section => section.closest('[data-id]').dataset.id));
  jobs.replaceChildren();
  const running = state.jobs.filter(job => active.has(job.status));
  const queued = state.jobs.filter(job => waiting.has(job.status));
  const finished = state.jobs.filter(job => !active.has(job.status) && !waiting.has(job.status));
  element('queue-state').textContent = state.jobs.length
    ? t('panel.queue_counts', {running: running.length, queued: queued.length}) : '';
  if (!state.jobs.length) jobs.append(node('p', projects.value
    ? t('panel.project_empty') : t('panel.select_project')));
  for (const job of [...running, ...queued, ...finished]) {
    const row = node('details', '');
    row.dataset.id = job.id;
    row.open = opened.has(job.id);
    const summary = node('summary', '');
    summary.append(node('span', t('status.' + job.status, {}, t('status.unknown')), 'status'), job.title || job.id);
    if (job.scope === 'workspace_write') summary.append(node('span', t('panel.write_badge'), 'badge'));
    row.append(summary);
    const metadata = [localDate(job.updated_at)];
    if (job.requested_provider !== undefined) {
      metadata.push(job.requested_provider || t('workflow.auto'));
    }
    if (panelLocale.expert) {
      metadata.push(job.provider, job.id);
      if (job.model) metadata.push(t('panel.model') + ' · ' + job.model);
      if (job.effort) metadata.push(t('panel.effort') + ' · ' + job.effort);
    }
    if (metadata.some(Boolean)) row.append(node('p', metadata.filter(Boolean).join(' · ')));
    if (job.next_retry_at) row.append(node('p', t('panel.next_attempt', {date: localDate(job.next_retry_at)})));
    if (job.error) row.append(node('pre', job.error));
    if (job.result) row.append(node('pre', job.result));
    if (job.who_did_the_work?.length) {
      const attribution = workAttribution.details();
      attribution.open = openedAttribution.has(job.id);
      workAttribution.render(attribution, job.who_did_the_work, localDate);
      row.append(attribution);
    }
    jobs.append(row);
  }
  renderQuotas(state);
  // Deliverables are verified on disk, so list them again only when a job finishes or starts.
  const key = projects.value + '|' + finished.map(job => job.id + job.status).join(',') + '|' + running.length;
  if (key !== deliveryKey) {
    deliveryKey = key;
    void loadDeliverables(generation);
  }
}

const ollamaDiscovery = element('ollama-discover');
const ollamaSelection = element('ollama-selection');
const ollamaModel = element('ollama-model');
const ollamaMessage = element('ollama-message');
let ollamaModels = [];
let ollamaRequest = 0;

function resetOllama() {
  ollamaRequest++;
  ollamaModels = [];
  ollamaDiscovery.disabled = false;
  ollamaSelection.hidden = true;
  ollamaModel.replaceChildren();
  ollamaMessage.textContent = '';
}

function renderOllama() {
  const selection = ollamaModel.value;
  const project = catalog.find(project => project.id === projects.value);
  const options = [new Option(t('setup.ollama_select'), '')];
  for (const model of ollamaModels) {
    const details = [];
    if (model.estimated_memory_gb != null) {
      const size = Math.round(model.estimated_memory_gb * 100) / 100;
      details.push(t('setup.ollama_memory', {size: panelLocale.number(size)}));
    }
    if (model.fits_ram == null) details.push(t('setup.ollama_fit_unknown'));
    const providers = model.providers.filter(name => project?.providers.includes(name));
    if (model.fits_ram === false || !providers.length) {
      details.push(t(model.fits_ram === false ? 'setup.ollama_over_budget' : 'setup.ollama_unconfigured'));
      const option = new Option([model.name, ...details].join(' · '), '');
      option.disabled = true;
      options.push(option);
      continue;
    }
    for (const name of providers) {
      options.push(new Option([model.name, ...details, name].join(' · '), name));
    }
  }
  ollamaModel.replaceChildren(...options);
  if (selection && options.some(option => option.value === selection)) ollamaModel.value = selection;
  ollamaSelection.hidden = !ollamaModels.length;
}

ollamaDiscovery.addEventListener('click', async () => {
  resetOllama();
  const current = ollamaRequest;
  const query = provider.value.startsWith('local-') ? '?provider=' + encodeURIComponent(provider.value) : '';
  ollamaDiscovery.disabled = true;
  ollamaMessage.textContent = t('setup.ollama_loading');
  try {
    const data = await request('/api/setup/ollama/models' + query);
    if (current !== ollamaRequest) return;
    ollamaModels = data.models;
    renderOllama();
    ollamaMessage.textContent = ollamaModels.length ? '' : t('setup.ollama_empty');
  } catch (error) {
    if (current === ollamaRequest) ollamaMessage.textContent = error.message;
  } finally {
    if (current === ollamaRequest) ollamaDiscovery.disabled = false;
  }
});
ollamaModel.addEventListener('change', () => { provider.value = ollamaModel.value; });
provider.addEventListener('change', resetOllama);

function selectedScope() {
  return scopeInputs.find(input => input.checked)?.value || 'read_only';
}

function showScope() {
  const writes = selectedScope() === 'workspace_write';
  element('ollama-controls').hidden = writes;
  if (writes && ollamaModel.value) {
    provider.value = '';
    resetOllama();
  }
  element('read-help').hidden = writes;
  element('write-help').hidden = !writes;
  prompt.placeholder = t(writes ? 'panel.write_prompt' : 'panel.project_prompt');
}

async function loadDeliverables(current) {
  const project = projects.value;
  if (!project || !token) return;
  try {
    const data = await request('/api/projects/' + encodeURIComponent(project) + '/deliverables');
    if (current !== generation || project !== projects.value) return;
    renderDeliverables(project, data.deliverables || []);
  } catch (error) {
    if (current === generation) deliverableMessage.textContent = error.message;
  }
}

function renderDeliverables(project, items) {
  const pending = items.filter(item => !item.applied).reverse();
  element('deliverables-section').hidden = !items.length;
  deliverables.replaceChildren();
  if (!pending.length) deliverables.append(node('p', t('panel.deliverables_empty')));
  for (const item of pending) {
    const row = node('details', '');
    const summary = node('summary', '');
    summary.append(node('span', item.verified ? localDate(item.created_at) : t('panel.deliverable_unverified'), 'status'),
      item.branch_name || item.task_id);
    row.append(summary);
    if (!item.verified) {
      deliverables.append(row);
      continue;
    }
    const counts = item.diff_summary;
    row.append(node('p', t('panel.deliverable_files', {
      count: item.file_count, added: counts.added, modified: counts.modified, deleted: counts.deleted,
    })));
    const list = node('ul', '');
    for (const file of item.files) list.append(node('li', file.status + ' · ' + file.path));
    row.append(list);
    if (item.skipped_sensitive_files.length) {
      row.append(node('p', t('panel.deliverable_skipped', {files: item.skipped_sensitive_files.join(', ')})));
    }
    const preview = node('button', t('panel.deliverable_preview'));
    preview.type = 'button';
    const diff = node('div', '');
    preview.addEventListener('click', async () => {
      const current = generation;
      preview.disabled = true;
      deliverableMessage.textContent = '';
      diff.replaceChildren(node('p', t('panel.deliverable_preview_loading')));
      try {
        const data = await request('/api/projects/' + encodeURIComponent(project) + '/deliverables/'
          + encodeURIComponent(item.task_id) + '/preview');
        if (current !== generation) return;
        if (data.manifest_sha256 !== item.manifest_sha256) {
          diff.replaceChildren();
          deliverableMessage.textContent = t('panel.deliverable_preview_mismatch');
          await loadDeliverables(current);
          return;
        }
        renderPreview(diff, data);
      } catch (error) {
        diff.replaceChildren();
        if (current === generation) deliverableMessage.textContent = error.message;
      }
      preview.disabled = false;
    });
    row.append(preview, diff);
    const apply = node('button', t('panel.deliverable_apply'));
    apply.type = 'button';
    apply.addEventListener('click', async () => {
      if (!confirm(t('panel.deliverable_apply_confirm', {count: item.file_count}))) return;
      const current = generation;
      apply.disabled = true;
      deliverableMessage.textContent = '';
      try {
        const result = await request('/api/projects/' + encodeURIComponent(project) + '/deliverables/'
          + encodeURIComponent(item.task_id) + '/apply', {confirm: true, manifest_sha256: item.manifest_sha256});
        if (current !== generation) return;
        deliverableMessage.textContent = t('panel.deliverable_applied', {count: result.applied_count});
        await loadDeliverables(current);
      } catch (error) {
        if (current === generation) deliverableMessage.textContent = error.message;
        apply.disabled = false;
      }
    });
    row.append(apply);
    deliverables.append(row);
  }
}

function renderPreview(target, data) {
  target.replaceChildren();
  if (data.binary) target.append(node('p', t('panel.deliverable_preview_binary')));
  else if (!data.lines.length) target.append(node('p', t('panel.deliverable_preview_empty')));
  else {
    const block = node('div', '');
    block.className = 'diff';
    for (const line of data.lines) block.append(node('div', line.text + (line.clipped ? ' …' : ''), 'diff-' + line.kind));
    target.append(block);
  }
  if (data.truncated) {
    target.append(node('p', t('panel.deliverable_preview_truncated', {bytes: data.limit_bytes, lines: data.limit_lines})));
  }
}

function renderQuotas(state) {
  if (!panelLocale.expert) return;
  quotas.replaceChildren();
  for (const quota of state.quotas) {
    const name = quota.name.split(' · ').map(value => panelLocale.quotaName(value)).join(' · ');
    const fields = [name, t('quota.' + quota.status, {}, t('quota.unknown'))];
    if (quota.remaining_pct !== null) fields.push(t('panel.remaining', {percent: panelLocale.percent(quota.remaining_pct)}));
    const reset = localDate(quota.reset_at);
    if (reset) fields.push(t('panel.reset', {date: reset}));
    quotas.append(node('li', fields.join(' · ')));
  }
  if (!state.quotas.length) quotas.append(node('li', t('panel.no_agents')));
  const status = [t(state.clock_skew_suspected ? 'panel.clock_skew' : 'panel.last_observations')];
  if (state.expert?.codex_quota_conflict) status.push(t('panel.codex_quota_conflict'));
  element('quota-status').textContent = status.join(' ');
  panelLocale.renderExpert(element('project-expert'), state.expert);
}

async function refresh(current) {
  if (current !== generation || !token) return;
  const project = projects.value;
  const locale = panelLocale.catalog;
  try {
    const state = await request(project ? '/api/projects/' + encodeURIComponent(project) : '/api/quota');
    if (current !== generation || locale !== panelLocale.catalog) return;
    render({jobs: [], ...state});
    notice.textContent = '';
  } catch (error) {
    if (current === generation && locale === panelLocale.catalog) notice.textContent = error.message;
  } finally {
    if (current === generation && locale === panelLocale.catalog) {
      timer = setTimeout(() => refresh(current), project ? 2000 : 10000);
    }
  }
}

function selectProject() {
  clearTimeout(timer);
  previousState = '';
  renderedState = null;
  jobs.replaceChildren();
  quotas.replaceChildren();
  deliverables.replaceChildren();
  deliverableMessage.textContent = '';
  element('deliverables-section').hidden = true;
  deliveryKey = null;
  element('project-expert').replaceChildren();
  element('queue-state').textContent = '';
  element('quota-status').textContent = t('panel.loading_quota');
  quotaMessage.textContent = '';
  queueMessage.textContent = '';
  const project = catalog.find(project => project.id === projects.value);
  element('project-path').textContent = project?.path || t('panel.empty_projects');
  resetOllama();
  provider.replaceChildren(new Option(t('workflow.auto'), ''),
    ...(project?.providers || []).map(name => new Option(name, name)));
  queue.hidden = !project;
  projects.disabled = !project;
  refresh(++generation);
}

function setProjects(items, selection) {
  catalog = items;
  projects.replaceChildren(...(catalog.length
    ? catalog.map(project => new Option(project.name, project.id)) : [new Option(t('panel.no_projects'), '')]));
  if (selection) projects.value = selection;
  selectProject();
}

async function unlockPanel(accessKey) {
  unlock.querySelector('button').disabled = true;
  token = accessKey;
  key.value = '';
  try {
    const data = await request('/api/projects');
    panelLocale.apply(await request('/api/ui/preferences'));
    storedKey(token);
    unlock.hidden = true;
    panel.hidden = false;
    lock.hidden = false;
    notice.textContent = '';
    setProjects(data.projects);
    verifySetup.disabled = telegramCheck.disabled = true;
    const current = wizardSession;
    void loadWizard('/api/setup/status', 'setup-message', state => { setupState = state; }).finally(() => {
      if (current === wizardSession) verifySetup.disabled = false;
    });
    void loadWizard('/api/setup/telegram/status', 'telegram-message', state => { telegramState = state; }).finally(() => {
      if (current === wizardSession) telegramCheck.disabled = false;
    });
    void panelUpdates.start(request);
  } catch (error) {
    token = '';
    storedKey('');
    notice.textContent = error.message;
    key.focus();
  } finally {
    unlock.querySelector('button').disabled = false;
  }
}

unlock.addEventListener('submit', event => {
  event.preventDefault();
  void unlockPanel(key.value.trim());
});

function redrawPreferences() {
  clearTimeout(timer);
  renderWizards();
  renderOllama();
  if (provider.options.length) provider.options[0].textContent = t('workflow.auto');
  if (!catalog.length) {
    projects.options[0].textContent = t('panel.no_projects');
    element('project-path').textContent = t('panel.empty_projects');
  }
  previousState = '';
  deliveryKey = null;
  showScope();
  if (renderedState) render(renderedState);
  void refresh(generation);
}

panelLocale.bind(request, redrawPreferences, () => generation);
window.addEventListener('pageshow', event => {
  if (!event.persisted || !token) return;
  const current = generation;
  void request('/api/ui/preferences').then(preferences => {
    if (current !== generation || (preferences.lang === panelLocale.language && preferences.mode === panelLocale.mode)) return;
    panelLocale.apply(preferences);
    redrawPreferences();
  }).catch(() => {});
});

lock.addEventListener('click', () => {
  clearTimeout(timer);
  generation++;
  wizardSession++;
  resetOllama();
  token = '';
  panelUpdates.reset();
  storedKey('');
  catalog = [];
  previousState = '';
  renderedState = null;
  deliveryKey = null;
  element('deliverables-section').hidden = true;
  for (const item of [jobs, quotas, projects, provider, element('project-path'), element('queue-state'),
                      element('project-expert'), notice, queueMessage, quotaMessage, deliverables,
                      deliverableMessage]) item.replaceChildren();
  prompt.value = '';
  setupState = telegramState = undefined;
  workspaceForm.reset();
  workspaceForm.hidden = true;
  workspaceForm.querySelector('button').disabled = false;
  telegramForm.reset();
  telegramToken.readOnly = telegramUsers.readOnly = telegramAcknowledged.disabled = false;
  resetTelegramConfirmation();
  for (const id of ['setup-summary', 'setup-system', 'setup-providers', 'setup-workspace', 'setup-message',
                    'telegram-configured', 'telegram-message']) element(id).replaceChildren();
  panel.hidden = true;
  lock.hidden = true;
  unlock.hidden = false;
  key.focus();
});

projects.addEventListener('change', () => {
  prompt.value = '';
  selectProject();
});
quotaRefresh.addEventListener('click', async () => {
  const current = generation;
  const project = projects.value;
  quotaRefresh.disabled = true;
  quotaMessage.textContent = t('panel.checking_quotas');
  try {
    const state = await request('/api/quota', project ? {project_id: project} : {});
    if (current !== generation) return;
    renderQuotas(state);
    quotaMessage.textContent = t('panel.quotas_checked');
  } catch (error) {
    if (current === generation) quotaMessage.textContent = error.message;
  } finally {
    quotaRefresh.disabled = false;
  }
});
queue.addEventListener('submit', async event => {
  event.preventDefault();
  if (!token || submit.disabled || !projects.value) return;
  const current = generation;
  const text = prompt.value;
  const scope = selectedScope();
  if (scope === 'workspace_write' && !confirm(t('panel.write_confirm'))) return;
  queueMessage.textContent = '';
  submit.disabled = true;
  try {
    const job = {project_id: projects.value, prompt: text};
    if (scope === 'workspace_write') job.scope = scope;
    if (panelLocale.expert && provider.value) job.provider = provider.value;
    if (!await panelUpdates.confirmSubmission() || current !== generation) return;
    await request('/api/jobs', job);
    if (current !== generation) return;
    if (prompt.value === text) prompt.value = '';
    queueMessage.textContent = t('panel.job_queued');
  } catch (error) {
    if (current === generation) queueMessage.textContent = error.message;
  } finally {
    submit.disabled = false;
  }
});
for (const input of scopeInputs) input.addEventListener('change', showScope);
const previousKey = storedKey();
if (/^[a-f0-9]{64}$/.test(previousKey)) void unlockPanel(previousKey);
""".encode("utf-8")

WORK_ATTRIBUTION_JS = """
'use strict';
const workAttribution = (() => {
  function node(tag, text) {
    const element = document.createElement(tag);
    if (text !== undefined) element.textContent = text;
    return element;
  }
  function section(label) {
    const details = node('details');
    details.append(node('summary', label), node('div'));
    return details;
  }
  function details() {
    const summary = section(t('panel.who_did_the_work'));
    summary.className = 'work-attribution';
    return summary;
  }
  function fields(row) {
    const labels = {
      profile: 'agent_profile', model: 'model', effort: 'effort',
      input_tokens: 'reported_input_tokens', output_tokens: 'reported_output_tokens',
    };
    return Object.entries(labels).map(([key, label]) => {
      const value = row[key];
      const text = value == null || value === 'unknown' ? t('panel.attribution_unknown')
        : typeof value === 'number' ? panelLocale.number(value) : value;
      return t('panel.' + label) + ' · ' + text;
    }).join(' · ');
  }
  function quotaLine(window, date) {
    return [
      panelLocale.quotaName(window.name || t('panel.attribution_unknown')),
      window.remaining_pct == null ? t('panel.remaining_unavailable')
        : t('panel.remaining', {percent: panelLocale.percent(window.remaining_pct)}),
      window.reset_at ? t('panel.recorded_reset', {date: date(window.reset_at)}) : t('panel.reset_unavailable'),
    ].join(' · ');
  }
  function render(details, rows, date) {
    const list = node('ul');
    for (const row of rows) {
      const label = row.subtask ? t('phase.child', {count: panelLocale.number(row.subtask)}) : t('panel.coordinator');
      const status = value => t('status.' + value, {}, t('status.unknown'));
      const item = node('li');
      item.append(node('strong', label + ' · ' + status(row.status)), node('p', fields(row)));
      if (!row.attempts.length) item.append(node('p', t('panel.no_launched_attempts')));
      for (const attempt of row.attempts) {
        const heading = [
          t('panel.attempt_number', {number: panelLocale.number(attempt.number)}),
          attempt.provider_switch ? t('panel.retry_provider_switch') : attempt.retry && t('panel.attempt_retry'),
          status(attempt.status),
        ].filter(Boolean).join(' · ');
        const entry = section(heading);
        entry.lastElementChild.append(node('p', fields(attempt)));
        for (const observation of attempt.account_quota_observations) {
          const label = t('panel.quota_' + observation.phase);
          const time = observation.observed_at ? t('panel.quota_observed', {date: date(observation.observed_at)}) : '';
          entry.lastElementChild.append(node('p', [label, time].filter(Boolean).join(' · ')));
          const windows = node('ul');
          const lines = observation.windows.map(window => quotaLine(window, date));
          for (const line of lines.length ? lines : [t('panel.no_windows')]) windows.append(node('li', line));
          entry.lastElementChild.append(windows);
        }
        item.append(entry);
      }
      list.append(item);
    }
    details.lastElementChild.replaceChildren(rows.length ? list : node('p', t('panel.attribution_unavailable')));
  }
  return {details, render};
})();
""".encode("utf-8")

PANEL_ASSETS = {
    "/": (HTML, "text/html; charset=utf-8"),
    "/panel.css": (CSS + UPDATE_CSS, "text/css; charset=utf-8"),
    "/panel.js": (JS, "text/javascript; charset=utf-8"),
    "/work-attribution.js": (WORK_ATTRIBUTION_JS, "text/javascript; charset=utf-8"),
}
