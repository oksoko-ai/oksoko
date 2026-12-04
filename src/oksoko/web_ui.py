"""Packaged browser assets for the standard-library panel."""

HTML = """<!doctype html>
<html lang="tr">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>Projeler · Oksoko</title>
  <link rel="stylesheet" href="/theme.css">
  <link rel="stylesheet" href="/panel.css">
  <script src="/panel.js" defer></script>
</head>
<body>
  <header><h1>Oksoko</h1><a href="/">Sohbete dön</a><button id="lock" type="button" hidden>Kilitle</button></header>
  <main>
    <form id="unlock">
      <label for="key">Erişim anahtarı</label>
      <p>Terminalde <code>oksoko web</code> komutunun gösterdiği dosyadaki anahtarı gir.</p>
      <input id="key" type="password" required maxlength="64" autocomplete="off" spellcheck="false">
      <button>Paneli aç</button>
    </form>
    <p id="notice" role="status"></p>
    <div id="panel" hidden>
      <section>
        <label for="projects">Proje</label>
        <select id="projects" aria-describedby="project-path"></select>
        <p id="project-path"></p>
        <form id="queue" hidden>
          <label for="provider">Başlangıç ajanı</label>
          <select id="provider"></select>
          <label for="prompt">Tek ajanla salt okunur iş</label>
          <textarea id="prompt" required maxlength="2000" rows="4" placeholder="Oksoko neyi incelesin?"></textarea>
          <button id="submit">İşi sıraya al</button>
          <p>Her ajan denemesi en fazla 2 dakika sürer. Panel sunucusu durduğunda sıradaki işler silinir.</p>
          <p id="queue-message" role="status"></p>
        </form>
      </section>
      <section aria-labelledby="jobs-title">
        <h2 id="jobs-title">Proje işleri</h2>
        <p id="queue-state"></p>
        <div id="jobs"></div>
      </section>
      <section aria-labelledby="quota-title">
        <div class="quota-heading">
          <h2 id="quota-title">Ajan kotaları</h2>
          <button id="quota-refresh" type="button">Güncelle</button>
        </div>
        <p id="quota-status">Kayıtlı son ölçümler gösteriliyor.</p>
        <p id="quota-message" role="status"></p>
        <ul id="quotas"></ul>
      </section>
    </div>
  </main>
</body>
</html>
""".encode("utf-8")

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
const active = new Set(['starting', 'leased', 'running']);
const waiting = new Set(['queued', 'pending', 'paused_quota', 'blocked', 'needs_review']);
const labels = {
  starting: 'Başlıyor', leased: 'Başlıyor', running: 'Çalışıyor', queued: 'Sırada',
  pending: 'Bekliyor', paused_quota: 'Kota bekliyor', blocked: 'Engellendi',
  needs_review: 'İnceleme bekliyor', succeeded: 'Tamamlandı', failed: 'Tamamlanamadı', canceled: 'Durduruldu'
};
const quotaLabels = {
  available: 'Kullanılabilir', limited: 'Sınırlı', exhausted: 'Kota doldu', stale: 'Eski ölçüm',
  unknown: 'Kota bilgisi yok', auth_required: 'Oturum açılması gerekiyor', offline: 'Çevrimdışı'
};
const modelGroups = new Map([['Gemini Models', 'Gemini modelleri'], ['Claude and GPT models', 'Claude ve GPT modelleri']]);
const percent = new Intl.NumberFormat('tr-TR', {style: 'percent', maximumFractionDigits: 1});
const dateTime = new Intl.DateTimeFormat('tr-TR', {dateStyle: 'short', timeStyle: 'short'});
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
let timer;

function node(tag, text, className) {
  const item = document.createElement(tag);
  item.textContent = text;
  if (className) item.className = className;
  return item;
}

async function request(path, job) {
  const target = new URL(path, location.href);
  if (target.origin !== location.origin) throw new Error('İstek adresi panelle eşleşmiyor.');
  const headers = {Authorization: 'Bearer ' + token};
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
    throw new Error('Panele ulaşılamadı. Tekrar dene.');
  }
  const value = await response.json().catch(() => null);
  if (!response.ok || !value) {
    const errors = {
      400: 'İstek geçersiz. Girilen bilgileri kontrol et.',
      401: 'Erişim anahtarını kontrol et. Gerekirse paneli kilitleyip yeniden aç.',
      403: 'İstek panel tarafından reddedildi.',
      404: 'Proje kaydı bulunamadı.',
      409: 'Kotalar zaten güncelleniyor.',
      503: 'İş sırası dolu veya panel kapanıyor. Biraz sonra tekrar dene.'
    };
    throw new Error(errors[response.status] || 'İşlem tamamlanamadı. Tekrar dene.');
  }
  return value;
}

function localDate(value) {
  const time = value ? Date.parse(value) : NaN;
  return Number.isNaN(time) ? '' : dateTime.format(time);
}

function render(state) {
  const encoded = JSON.stringify(state);
  if (encoded === previousState) return;
  previousState = encoded;
  const opened = new Set(Array.from(jobs.querySelectorAll('details[open]'), row => row.dataset.id));
  jobs.replaceChildren();
  const running = state.jobs.filter(job => active.has(job.status));
  const queued = state.jobs.filter(job => waiting.has(job.status));
  const finished = state.jobs.filter(job => !active.has(job.status) && !waiting.has(job.status));
  element('queue-state').textContent = state.jobs.length
    ? `${running.length} çalışıyor · ${queued.length} bekliyor veya engellendi` : '';
  if (!state.jobs.length) jobs.append(node('p', projects.value
    ? 'Bu projede henüz iş yok.' : 'Proje işlerini görmek için bir proje seç.'));
  for (const job of [...running, ...queued, ...finished]) {
    const row = node('details', '');
    row.dataset.id = job.id;
    row.open = opened.has(job.id);
    const summary = node('summary', '');
    summary.append(node('span', labels[job.status] || 'Durum bilinmiyor', 'status'), job.title || job.id);
    row.append(summary);
    row.append(node('p', [job.provider, localDate(job.updated_at), job.id].filter(Boolean).join(' · ')));
    if (job.next_retry_at) row.append(node('p', 'Sonraki deneme ' + localDate(job.next_retry_at)));
    if (job.error) row.append(node('pre', job.error));
    if (job.result) row.append(node('pre', job.result));
    jobs.append(row);
  }
  renderQuotas(state);
}

function renderQuotas(state) {
  quotas.replaceChildren();
  for (const quota of state.quotas) {
    const name = quota.name.split(' · ').map(value => modelGroups.get(value) ?? value).join(' · ');
    const fields = [name, quotaLabels[quota.status] || quotaLabels.unknown];
    if (quota.remaining_pct !== null) fields.push(`${percent.format(quota.remaining_pct / 100)} kaldı`);
    const reset = localDate(quota.reset_at);
    if (reset) fields.push(`Yenilenme ${reset}`);
    quotas.append(node('li', fields.join(' · ')));
  }
  if (!state.quotas.length) quotas.append(node('li', 'Ajan listesi boş.'));
  element('quota-status').textContent = state.clock_skew_suspected
    ? 'Kota ölçümlerinin saatinde tutarsızlık olabilir.' : 'Kayıtlı son ölçümler gösteriliyor.';
}

async function refresh(current) {
  if (current !== generation || !token) return;
  const project = projects.value;
  try {
    const state = await request(project ? '/api/projects/' + encodeURIComponent(project) : '/api/quota');
    if (current !== generation) return;
    render({jobs: [], ...state});
    notice.textContent = '';
  } catch (error) {
    if (current === generation) notice.textContent = error.message;
  } finally {
    if (current === generation) timer = setTimeout(() => refresh(current), project ? 2000 : 10000);
  }
}

function selectProject() {
  clearTimeout(timer);
  previousState = '';
  jobs.replaceChildren();
  quotas.replaceChildren();
  element('queue-state').textContent = '';
  element('quota-status').textContent = 'Kota bilgisi yükleniyor…';
  quotaMessage.textContent = '';
  queueMessage.textContent = '';
  const project = catalog.find(project => project.id === projects.value);
  element('project-path').textContent = project?.path || 'Proje listesi boş. Projesiz iş başlatmak için sohbete dön.';
  provider.replaceChildren(new Option('Oksoko seçsin', ''),
    ...(project?.providers || []).map(name => new Option(name, name)));
  queue.hidden = !project;
  projects.disabled = !project;
  refresh(++generation);
}

async function unlockPanel(accessKey) {
  unlock.querySelector('button').disabled = true;
  token = accessKey;
  key.value = '';
  try {
    const data = await request('/api/projects');
    catalog = data.projects;
    storedKey(token);
    projects.replaceChildren(...(catalog.length
      ? catalog.map(project => new Option(project.name, project.id)) : [new Option('Proje eklenmemiş', '')]));
    unlock.hidden = true;
    panel.hidden = false;
    lock.hidden = false;
    notice.textContent = '';
    selectProject();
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

const previousKey = storedKey();
if (/^[a-f0-9]{64}$/.test(previousKey)) void unlockPanel(previousKey);

lock.addEventListener('click', () => {
  clearTimeout(timer);
  generation++;
  token = '';
  storedKey('');
  catalog = [];
  previousState = '';
  for (const item of [jobs, quotas, projects, provider, element('project-path'), element('queue-state'),
                      notice, queueMessage, quotaMessage]) item.replaceChildren();
  prompt.value = '';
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
  quotaMessage.textContent = 'Kotalar kontrol ediliyor…';
  try {
    const state = await request('/api/quota', project ? {project_id: project} : {});
    if (current !== generation) return;
    renderQuotas(state);
    quotaMessage.textContent = 'Kota kontrolü tamamlandı.';
  } catch (error) {
    if (current === generation) quotaMessage.textContent = error.message;
  } finally {
    quotaRefresh.disabled = false;
  }
});
queue.addEventListener('submit', async event => {
  event.preventDefault();
  const current = generation;
  const text = prompt.value;
  queueMessage.textContent = '';
  submit.disabled = true;
  try {
    const job = {project_id: projects.value, prompt: text};
    if (provider.value) job.provider = provider.value;
    await request('/api/jobs', job);
    if (current !== generation) return;
    if (prompt.value === text) prompt.value = '';
    queueMessage.textContent = 'İş sıraya alındı.';
  } catch (error) {
    if (current === generation) queueMessage.textContent = error.message;
  } finally {
    submit.disabled = false;
  }
});
""".encode("utf-8")

PANEL_ASSETS = {
    "/": (HTML, "text/html; charset=utf-8"),
    "/panel.css": (CSS, "text/css; charset=utf-8"),
    "/panel.js": (JS, "text/javascript; charset=utf-8"),
}
