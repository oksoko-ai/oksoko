"""Packaged assets for the project-free conversation screen."""

from oksoko.web_theme import THEME_CSS

_HTML = """<!doctype html>
<html lang="tr">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>Oksoko</title>
  <link rel="icon" href="/oksoko-symbol.png" type="image/png">
  <link rel="stylesheet" href="/theme.css">
  <link rel="stylesheet" href="/chat.css">
  <script src="/chat.js" defer></script>
</head>
<body>
  <noscript><p>Sohbeti açmak için JavaScript’i etkinleştir.</p></noscript>
  <main id="locked" class="locked" hidden>
    <div class="brand"><img src="/oksoko-symbol.png" alt="" width="32" height="36"> Oksoko</div>
    <h1>Sohbetin kilidini aç</h1>
    <form id="unlock-form">
      <label for="access-key">Erişim anahtarı</label>
      <p id="key-help">Terminalde <code>oksoko web</code> komutunun gösterdiği dosyadaki anahtarı gir.</p>
      <input id="access-key" type="password" maxlength="64" required autocomplete="off"
        autocapitalize="none" spellcheck="false" aria-describedby="key-help">
      <button class="primary" id="unlock-button">Kilidi aç</button>
    </form>
    <p id="unlock-note" class="error" role="alert"></p>
  </main>
  <p id="checking" class="checking" role="status" hidden>Erişim denetleniyor…</p>

  <div id="app" class="shell" hidden>
    <header class="top">
      <button id="menu" class="outline" type="button" aria-expanded="false"
        aria-controls="sidebar">Menü</button>
      <span id="current-title">Yeni sohbet</span>
      <img class="top-mark" src="/oksoko-symbol.png" alt="Oksoko" width="24" height="28">
    </header>
    <aside id="sidebar" class="sidebar" aria-label="Oksoko menüsü">
      <div class="brand"><img src="/oksoko-symbol.png" alt="" width="32" height="36"> Oksoko</div>
      <button id="new-chat" class="primary" type="button">
        <span aria-hidden="true">+</span> Yeni sohbet
      </button>
      <button id="open-work" class="outline" type="button">İşler <span id="active-count" hidden></span></button>
      <nav class="history" aria-labelledby="history-title">
        <div class="history-head">
          <h2 id="history-title">Sohbet geçmişi</h2>
          <button id="refresh-history" type="button" aria-label="Sohbet geçmişini yenile">Yenile</button>
        </div>
        <ul id="history-list"></ul>
        <p id="history-note" role="status"></p>
      </nav>
      <div class="side-foot">
        <button id="open-settings" type="button">Ayarlar</button>
      </div>
    </aside>

    <main class="main">
      <section id="chat-view" class="chat" aria-label="Sohbet">
        <div id="welcome" class="welcome column">
          <h1>Bugün ne konuşalım?</h1>
          <p>Aklındakini kendi kelimelerinle yaz.</p>
        </div>
        <div id="transcript" class="transcript" hidden>
          <div id="thread" class="thread column" role="region" tabindex="0"
            aria-label="Sohbet mesajları"></div>
          <div id="chat-work" class="column work-list" aria-label="Bu sohbetteki işler" hidden></div>
        </div>
        <div class="compose-area">
          <div class="column">
            <form id="composer" class="composer">
              <label class="sr-only" for="draft">Mesajın</label>
              <textarea id="draft" rows="2" placeholder="Oksoko’ya yaz…"></textarea>
              <div class="compose-tools">
                <p id="send-status" role="status"></p>
                <button type="button" class="outline" id="start-work">İş ver</button>
                <button class="primary" id="send">Gönder <span aria-hidden="true">↑</span></button>
              </div>
              <p id="chat-error" class="error" role="alert"></p>
            </form>
            <div id="examples" class="examples" role="group" aria-label="Sohbet örnekleri">
              <button type="button" class="outline"
                data-prompt="Bir buluşmayı ertelemek için kısa ve kibar bir mesaj yazmama yardım et.">Mesaj yazmama yardım et</button>
              <button type="button" class="outline"
                data-prompt="Hafta sonu için dinlenmeye de zaman bırakan bir plan yapmama yardım et.">Hafta sonunu planlayalım</button>
            </div>
          </div>
        </div>
      </section>

      <section id="work-view" class="settings work-view column" aria-labelledby="work-title" hidden>
        <header class="work-heading">
          <div><h1 id="work-title" tabindex="-1">İşler</h1><p id="work-summary" role="status"></p></div>
          <button id="work-new" type="button" class="primary">Yeni iş</button>
        </header>
        <p id="work-note" class="error" role="alert"></p>
        <div id="work-list" class="work-list"></div>
      </section>

      <section id="settings" class="settings column" aria-labelledby="settings-title" hidden>
        <h1 id="settings-title" tabindex="-1">Ayarlar</h1>
        <section class="setting" aria-labelledby="services-title">
          <h2 id="services-title">Sohbet hizmetleri</h2>
          <p id="service-status" role="status"></p>
          <ul id="providers" hidden></ul>
          <button id="refresh-status" class="outline" type="button">Durumu yenile</button>
        </section>
        <section class="setting" aria-labelledby="projects-title">
          <h2 id="projects-title">Projeler</h2>
          <a href="/projects">Proje panelini aç</a>
        </section>
        <section class="setting" aria-labelledby="access-title">
          <h2 id="access-title">Erişim</h2>
          <button id="lock" class="outline" type="button">Kilitle</button>
        </section>
        <button id="back-chat" type="button">Sohbete dön</button>
      </section>
    </main>
    <dialog id="work-dialog" class="work-dialog" aria-labelledby="work-dialog-title">
      <form id="work-form">
        <h1 id="work-dialog-title">Oksoko’ya iş ver</h1>
        <label for="work-draft">Ne yapılmasını istiyorsun?</label>
        <textarea id="work-draft" rows="4" placeholder="Örneğin iki yaklaşımı karşılaştır ve bir rapor hazırla." required></textarea>
        <label for="work-mode">Çalışma biçimi</label>
        <select id="work-mode">
          <option value="analysis">Analiz ekibi</option>
          <option value="auto">Oksoko seçsin</option>
          <option value="council">Farklı görüşleri topla · Council</option>
          <option value="court">Yanıtı bağımsız değerlendir · Court</option>
          <option value="tournament">İki çözümü karşılaştır · Tournament</option>
          <option value="shadow">Riskleri gözden geçir · Shadow Agent</option>
          <option value="autopilot">Bir saate planla · Autopilot</option>
        </select>
        <p id="mode-detail" class="work-muted"></p>
        <label for="work-folder">Proje veya klasör (isteğe bağlı)</label>
        <select id="work-folder" aria-describedby="work-folder-path">
          <option value="">Klasör seçmeden devam et</option>
        </select>
        <div class="work-actions">
          <button id="work-folder-up" type="button" class="outline" hidden>Üst klasör</button>
          <button id="work-folder-down" type="button" class="outline" hidden>Alt klasörler</button>
        </div>
        <p id="work-folder-path" class="work-muted" aria-live="polite"></p>
        <div id="work-schedule" hidden>
          <label for="work-time">Çalışma zamanı (bu cihazın saati)</label>
          <input type="datetime-local" id="work-time">
        </div>
        <div class="work-file">
          <label for="work-file">Dosya ekle (isteğe bağlı)</label>
          <input type="file" id="work-file" accept=".txt,.md,.csv,.json,.log,.png,.jpg,.jpeg,.webp">
          <button type="button" id="work-remove-file" class="outline" hidden>Kaldır</button>
          <p class="work-muted">Metin dosyası veya 2 MB’a kadar PNG, JPEG, WebP.</p>
        </div>
        <p id="work-form-note" class="error" role="alert"></p>
        <div class="work-actions">
          <button type="button" id="work-close" class="outline">Vazgeç</button>
          <button type="submit" id="work-submit" class="primary">İşi başlat</button>
        </div>
      </form>
    </dialog>
    <dialog id="work-approval" class="work-dialog" aria-labelledby="work-approval-title">
      <h1 id="work-approval-title">İşlemi kontrol et</h1>
      <div id="work-preview"></div>
      <p id="work-approval-note" class="error" role="alert"></p>
      <div class="work-actions">
        <button type="button" id="work-approval-close" class="outline">Vazgeç</button>
        <button type="button" id="work-confirm" class="primary">Onayla</button>
      </div>
    </dialog>
  </div>
</body>
</html>
"""

_CSS = """
:root {
  background: var(--paper);
  color: var(--ink);
  font: 15px/1.5 system-ui, sans-serif;
}
* { box-sizing: border-box; }
[hidden] { display: none !important; }
body, h1, h2, p { margin: 0; }
h1 {
  font: 400 clamp(2rem, 5vw, 2.85rem)/1.12 Georgia, serif;
  letter-spacing: -.035em;
}
h2 { font-size: 1rem; }
button, input, textarea { font: inherit; color: inherit; }
button {
  min-height: 44px;
  border: 1px solid transparent;
  border-radius: 9px;
  padding: .5rem .75rem;
  background: transparent;
  cursor: pointer;
}
button:hover { background: var(--quiet); }
button:disabled { opacity: .62; cursor: default; }
button.primary { color: var(--on-accent); background: var(--accent); }
button.primary:hover:enabled { filter: brightness(.92); }
.outline { border-color: var(--rule); }
a { color: var(--accent); text-underline-offset: .2em; }
:focus-visible { outline: 2px solid var(--focus); outline-offset: 2px; }
.sr-only {
  position: absolute;
  width: 1px;
  height: 1px;
  overflow: hidden;
  clip-path: inset(50%);
  white-space: nowrap;
}
.locked { width: min(100% - 2rem, 29rem); margin: clamp(2rem, 10vh, 6rem) auto; }
.locked h1 { margin: 1.35rem 0; }
.locked label { font-weight: 600; }
.locked form p { color: var(--muted); margin-top: .3rem; }
.locked input {
  display: block;
  width: 100%;
  margin: .75rem 0;
  padding: .65rem .75rem;
  background: var(--surface);
  border: 1px solid var(--rule);
  border-radius: 9px;
  font-size: 16px;
}
.checking { padding: 1.25rem; color: var(--muted); }
.error { color: var(--error); overflow-wrap: anywhere; }
.error:not(:empty) { margin-top: .55rem; }

.shell {
  display: grid;
  grid-template-rows: auto minmax(0, 1fr);
  height: 100vh;
  height: 100dvh;
}
.top {
  display: flex;
  align-items: center;
  min-width: 0;
  gap: .75rem;
  min-height: 57px;
  padding: .4rem .85rem;
  border-bottom: 1px solid var(--rule);
}
#current-title { flex: 1; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.top-mark { object-fit: contain; }
.sidebar {
  display: none;
  min-width: 0;
  min-height: 0;
  flex-direction: column;
  gap: .8rem;
  padding: 1.1rem .85rem .85rem;
  background: var(--sidebar);
  overflow: auto;
}
.shell.menu-open .sidebar { display: flex; }
.shell.menu-open .main { display: none; }
.brand {
  display: flex;
  align-items: center;
  gap: .65rem;
  font: 400 1.65rem/1 Georgia, serif;
}
.sidebar .brand { margin: .1rem .35rem .55rem; }
.brand img { object-fit: contain; }
@media (prefers-color-scheme: dark) {
  .top { background: var(--sidebar); }
  .top-mark, .brand img { filter: saturate(.85) brightness(2.15); }
}
#new-chat, .side-foot button, .history li button { text-align: left; }
.history { border-top: 1px solid var(--rule); padding-top: .45rem; }
.history-head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: .25rem;
  padding-left: .65rem;
  color: var(--muted);
}
.history-head h2, .history-head button, #history-note { font-size: .83rem; }
.history ul { padding: 0; margin: .15rem 0 0; list-style: none; }
.history li button, .side-foot button { width: 100%; overflow-wrap: anywhere; }
[aria-current="page"] { background: var(--quiet); }
#history-note { padding-inline: .65rem; color: var(--muted); overflow-wrap: anywhere; }
.side-foot { margin-top: auto; border-top: 1px solid var(--rule); padding-top: .5rem; }

.main { min-height: 0; min-width: 0; overflow: auto; }
.column { width: min(100%, 620px); margin-inline: auto; }
.chat { display: flex; flex-direction: column; min-height: 100%; }
.chat.in-conversation { height: 100%; }
.welcome { padding: 0 .85rem; margin-top: 2.6rem; margin-bottom: 1.5rem; }
.welcome p { margin-top: .65rem; color: var(--muted); }
.transcript { flex: 1; min-height: 0; overflow: auto; }
.thread { display: grid; gap: 1.1rem; padding: 1.4rem .85rem; }
.thread:focus-visible { outline-offset: -2px; }
.compose-area { padding: 0 .85rem 1.1rem; }
.in-conversation .compose-area { padding-top: .65rem; border-top: 1px solid var(--rule); }
.composer {
  padding: .55rem .65rem;
  border: 1px solid var(--rule);
  background: var(--surface);
  border-radius: 15px;
}
.composer textarea {
  display: block;
  width: 100%;
  min-height: 3.4rem;
  max-height: 28vh;
  resize: vertical;
  padding: .35rem;
  border: 0;
  border-radius: 7px;
  background: transparent;
  font-size: 16px;
}
.composer textarea::placeholder { color: var(--muted); }
.compose-tools { display: flex; align-items: center; gap: .5rem; margin-top: .3rem; }
#send-status { flex: 1; color: var(--muted); font-size: .86rem; }
#send { flex: none; }
.examples { display: flex; flex-wrap: wrap; gap: .45rem; margin-top: .75rem; }
.examples button { font-size: .87rem; text-align: left; }
.message { min-width: 0; overflow-wrap: anywhere; }
.message h2 { font-size: .83rem; color: var(--muted); margin-bottom: .3rem; }
.message.user {
  justify-self: end;
  width: fit-content;
  max-width: min(88%, 345px);
  padding: .6rem .85rem;
  background: var(--quiet);
  border-radius: 12px 12px 3px 12px;
}
.message p { white-space: pre-wrap; }
.message :is(p, ul, ol, h3, pre) { margin: 0; }
.message :is(p, ul, ol, h3, pre) + :is(p, ul, ol, h3, pre) { margin-top: .65rem; }
.message :is(ul, ol) { padding-left: 1.4rem; }
.message h3 { font: 600 1.16rem/1.25 Georgia, serif; }
.message code { background: var(--quiet); padding: .08em .2em; border-radius: .2rem; }
.message pre {
  background: var(--quiet);
  padding: .7rem;
  border-radius: .5rem;
  white-space: pre-wrap;
}
.message pre code { padding: 0; }

.settings { padding: 1.4rem .85rem 2rem; }
.setting {
  margin-top: .85rem;
  padding: 1rem;
  background: var(--surface);
  border: 1px solid var(--rule);
  border-radius: 13px;
  overflow-wrap: anywhere;
}
.setting p, .setting a, .setting button { margin-top: .35rem; }
.setting a { display: inline-block; padding-block: .6rem; }
#back-chat { margin-top: .55rem; }
.compose-tools { gap: .4rem; flex-wrap: wrap; }
.compose-tools p { min-width: 3rem; flex: 1; }
#open-work { text-align: left; }
#active-count { float: right; border-radius: 1rem; padding: 0 .45rem; background: var(--quiet); }
.work-heading { display: flex; justify-content: space-between; gap: .8rem; align-items: center; margin-bottom: 1rem; }
.work-heading p, .work-muted { color: var(--muted); font-size: .86rem; }
.work-list { display: grid; gap: .8rem; }
#chat-work { padding: 0 .85rem 1rem; }
.work-card {
  padding: .95rem 1rem; border: 1px solid var(--rule); border-radius: .9rem;
  background: var(--surface); display: grid; gap: .55rem; overflow-wrap: anywhere;
}
.work-card header { display: flex; flex-wrap: wrap; align-items: start; justify-content: space-between; gap: .45rem; }
.work-card h2 { font-size: 1rem; }
.work-state { display: inline-block; color: var(--accent); background: var(--quiet);
  border-radius: 1rem; padding: .08rem .6rem; font-size: .78rem; white-space: nowrap; }
.work-state:is([data-status="awaiting_approval"], [data-status="paused_quota"]) {
  color: var(--attention);
  background: var(--attention-surface);
}
.work-card ol, .work-card ul { margin: .3rem 0 0; padding-left: 1.2rem; }
.work-card li { margin-block: .2rem; }
.work-card summary { cursor: pointer; color: var(--accent); padding-block: .25rem; }
.work-card details { border-top: 1px solid var(--rule); padding-top: .35rem; }
.work-actions { display: flex; flex-wrap: wrap; gap: .45rem; }
.work-card .work-actions button { padding-inline: .65rem; }
.work-card .work-result { border-top: 1px solid var(--rule); padding: .65rem 0 .2rem; }
.work-dialog {
  width: min(100% - 1.5rem, 35rem); max-height: min(90dvh, 46rem); overflow: auto;
  color: var(--ink); background: var(--paper); border: 1px solid var(--rule);
  border-radius: 1rem; padding: clamp(.9rem, 4vw, 1.4rem);
}
.work-dialog::backdrop { background: var(--overlay); }
.work-dialog h1 { font-size: 1.8rem; margin-bottom: .85rem; }
.work-dialog form { display: grid; gap: .4rem; }
.work-dialog label { display: block; font-weight: 600; margin-top: .35rem; }
.work-dialog :is(textarea, select, input) {
  width: 100%; min-width: 0; border: 1px solid var(--rule); border-radius: .5rem;
  background: var(--surface); color: var(--ink); font: inherit; font-size: 16px; padding: .45rem .55rem;
}
.work-dialog textarea { resize: vertical; }
.work-dialog .work-actions { justify-content: flex-end; margin-top: .65rem; }
.work-preview-body { margin: .4rem 0 .7rem; padding: .65rem; max-height: 45vh; overflow: auto;
  white-space: pre-wrap; overflow-wrap: anywhere; border: 1px solid var(--rule); border-radius: .55rem; }
@media (max-width: 370px) {
  .compose-tools :is(button.primary, .outline) { padding-inline: .5rem; }
}
@media (min-width: 626px) {
  .shell {
    grid-template-columns: clamp(185px, 24vw, 240px) minmax(0, 1fr);
    grid-template-areas: "sidebar top" "sidebar main";
  }
  .sidebar, .shell.menu-open .sidebar { grid-area: sidebar; display: flex; border-right: 1px solid var(--rule); }
  .top { grid-area: top; padding-inline: 1.35rem; }
  .main, .shell.menu-open .main { grid-area: main; display: block; }
  #menu, .top-mark { display: none; }
  .welcome { margin-top: clamp(3rem, 10vh, 5rem); }
  .welcome, .thread, .settings { padding-inline: 1rem; }
  .compose-area { padding-inline: 1.35rem; }
}
"""

_JS = r"""
'use strict';

const storageKey = 'oksoko.access_key';
const keyPattern = /^[0-9a-f]{64}$/;
const byId = id => document.getElementById(id);
const app = byId('app');
const locked = byId('locked');
const keyField = byId('access-key');
const editor = byId('draft');
const sendButton = byId('send');
const menu = byId('menu');
const historyList = byId('history-list');
const mobile = window.matchMedia('(max-width: 625px)');

let session = null;
let status = null;
let chats = [];
let historyVersion = 0;
let selecting = null;
let sending = null;
let settingsOpen = false;
let workOpen = false;
let jobs = [];
let workPoll = 0;
let workVersion = 0;
let workRequest = null;
let workReady = null;
let approval = null;
const drafts = new Map();
const retries = new Map();
const drawnJobs = new Map();
let current = null;
let blankDraft = Symbol();

const localizedErrors = new Map([
  ['The request origin did not match the panel.', 'İstek panelin adresiyle eşleşmedi. Sayfayı yenileyip tekrar dene.'],
  ['Conversation not found.', 'Sohbet bulunamadı.'],
  ['Chat is busy. Try again in a moment.', 'Sohbet şu anda meşgul. Biraz sonra tekrar dene.'],
  ['This chat request was already submitted.', 'Bu mesaj daha önce gönderildi. Son yanıtı görmek için sohbeti yeniden aç.'],
  ['Could not access local conversation history.', 'Sohbet geçmişine ulaşılamadı.'],
  ['Chat needs an eligible provider. Ask the operator to check provider setup, login, and billing.',
    'Sohbet için kullanılabilir bir hizmet bulunamadı.'],
  ['The chat provider needs a login. Ask the operator to sign in.', 'Sohbet hizmetinde oturum açılması gerekiyor.'],
  ['The chat provider is out of capacity. Try again later.', 'Sohbet hizmeti kapasitesine ulaştı. Daha sonra tekrar dene.'],
  ['The chat provider could not complete the request. Try again.', 'Sohbet hizmeti yanıt veremedi. Tekrar dene.'],
  ['The chat provider returned an empty reply. Try again.', 'Sohbet hizmeti boş yanıt verdi. Tekrar dene.'],
  ['The chat provider returned an invalid reply. Try again.', 'Sohbet hizmeti geçerli bir yanıt veremedi. Tekrar dene.'],
  ['Could not run the chat request. Try again.', 'Mesaj işlenemedi. Tekrar dene.'],
  ['The message is too long.', 'Mesaj çok uzun. Kısaltıp tekrar dene.']
]);

function element(tag, text, className) {
  const node = document.createElement(tag);
  if (text !== undefined) node.textContent = text;
  if (className) node.className = className;
  return node;
}

function storedKey(value) {
  try {
    if (value === undefined) return sessionStorage.getItem(storageKey) || '';
    if (value) sessionStorage.setItem(storageKey, value);
    else sessionStorage.removeItem(storageKey);
  } catch {
    // A browser that blocks storage can still unlock this page.
  }
  return '';
}

function redact(text, key = session?.key) {
  return key ? text.split(key).join('[gizlendi]') : text;
}

function setMenu(open) {
  app.classList.toggle('menu-open', open);
  menu.setAttribute('aria-expanded', String(open));
  menu.textContent = open ? 'Menüyü kapat' : 'Menü';
}

function setLocked(message = '', focus = true) {
  session?.controller.abort();
  session = null;
  storedKey('');
  status = null;
  chats = [];
  current = null;
  selecting = null;
  sending = null;
  workOpen = false;
  jobs = [];
  workVersion++;
  clearTimeout(workPoll);
  workRequest = null;
  workReady = null;
  approval = null;
  for (const id of ['work-dialog', 'work-approval']) {
    if (byId(id).open) byId(id).close();
  }
  byId('work-form').reset();
  byId('work-preview').replaceChildren();
  byId('work-note').textContent = '';
  drawJobs();
  blankDraft = Symbol();
  drafts.clear();
  retries.clear();
  keyField.value = '';
  editor.value = '';
  historyList.replaceChildren();
  byId('thread').replaceChildren();
  byId('providers').replaceChildren();
  for (const id of ['history-note', 'send-status', 'chat-error', 'service-status', 'current-title']) {
    byId(id).textContent = '';
  }
  setMenu(false);
  app.hidden = true;
  byId('checking').hidden = true;
  locked.hidden = false;
  byId('unlock-button').disabled = false;
  byId('unlock-note').textContent = message;
  if (focus) keyField.focus();
}

async function api(path, body, owner = session) {
  const target = new URL(path, location.href);
  if (target.origin !== location.origin) throw new Error('İstek adresi panelle eşleşmiyor.');
  // Fetch in CORS mode keeps the Origin on POST even with Referrer-Policy: no-referrer.
  const options = {
    headers: {Authorization: 'Bearer ' + owner.key},
    signal: owner.controller.signal,
    credentials: 'omit',
    cache: 'no-store',
    redirect: 'error',
    mode: 'cors'
  };
  if (body !== undefined) {
    options.method = 'POST';
    options.headers['Content-Type'] = 'application/json';
    options.body = JSON.stringify(body);
  }

  let response;
  try {
    response = await fetch(target, options);
  } catch {
    throw new Error('Sunucuya ulaşılamadı. Tekrar dene.');
  }
  if (response.status === 401) {
    if (owner === session) setLocked('Erişim anahtarını kontrol edip tekrar dene.');
    throw new Error('Erişim anahtarı gerekli.');
  }
  const data = await response.json().catch(() => null);
  if (!response.ok || !data) {
    const message = typeof data?.error === 'string' && data.error
      ? localizedErrors.get(data.error) || redact(data.error, owner.key) : 'İşlem tamamlanamadı. Tekrar dene.';
    const error = new Error(message);
    error.retryable = data?.retryable === true;
    throw error;
  }
  return data;
}

function title(chat) {
  return chat?.title ? redact(chat.title) : 'Yeni sohbet';
}

function chatPath(id) {
  return '/api/chats/' + encodeURIComponent(id);
}

function drawHistory() {
  const focusedId = document.activeElement?.dataset.chatId;
  const rows = chats.map(chat => {
    const row = element('li');
    const button = element('button', title(chat));
    button.type = 'button';
    button.dataset.chatId = chat.id;
    if (!settingsOpen && (selecting?.id ?? current?.id) === chat.id) button.setAttribute('aria-current', 'page');
    row.append(button);
    return row;
  });
  historyList.replaceChildren(...rows);
  if (focusedId) {
    const focused = rows.find(row => row.firstElementChild.dataset.chatId === focusedId);
    (focused?.firstElementChild || byId('refresh-history')).focus();
  }
}

async function refreshHistory() {
  const owner = session;
  const version = ++historyVersion;
  const note = byId('history-note');
  note.textContent = 'Yükleniyor…';
  try {
    const data = await api('/api/chats');
    if (owner !== session || version !== historyVersion) return;
    chats = data.chats;
    drawHistory();
    note.textContent = chats.length ? '' : 'Henüz kayıtlı sohbet yok.';
  } catch (error) {
    if (owner === session && version === historyVersion) note.textContent = error.message;
  }
}

function inlineText(node, text) {
  const marks = /(`([^`\n]+)`|\*\*([^*\n]+)\*\*)/g;
  let start = 0;
  for (const match of text.matchAll(marks)) {
    node.append(text.slice(start, match.index), element(match[2] ? 'code' : 'strong', match[2] || match[3]));
    start = match.index + match[0].length;
  }
  node.append(text.slice(start));
}

function richText(node, text) {
  const fence = /^\s{0,3}\x60\x60\x60/;
  const heading = /^#{1,6}\s+(.+)/;
  const bullet = /^\s*(?:([-*+])|(\d+)\.)\s+(.+)/;
  const lines = text.replace(/\r\n?/g, '\n').split('\n');
  let index = 0;
  while (index < lines.length) {
    const line = lines[index++];
    if (!line.trim()) continue;
    if (fence.test(line)) {
      const code = [];
      while (index < lines.length && !fence.test(lines[index])) code.push(lines[index++]);
      if (index < lines.length) index++;
      const pre = element('pre');
      pre.append(element('code', code.join('\n')));
      node.append(pre);
    } else if (heading.test(line)) {
      const label = element('h3');
      inlineText(label, line.match(heading)[1]);
      node.append(label);
    } else if (bullet.test(line)) {
      let item = line.match(bullet);
      const ordered = Boolean(item[2]);
      const list = element(ordered ? 'ol' : 'ul');
      if (ordered) list.start = Number(item[2]);
      while (item && Boolean(item[2]) === ordered) {
        const li = element('li');
        inlineText(li, item[3]);
        list.append(li);
        item = lines[index]?.match(bullet);
        if (item && Boolean(item[2]) === ordered) index++;
      }
      node.append(list);
    } else {
      const paragraph = element('p');
      const parts = [line];
      while (index < lines.length && lines[index].trim()
        && !fence.test(lines[index]) && !heading.test(lines[index]) && !bullet.test(lines[index])) {
        parts.push(lines[index++]);
      }
      inlineText(paragraph, parts.join('\n'));
      node.append(paragraph);
    }
  }
}

function messageNode(message) {
  const user = message.role === 'user';
  const item = element('article', undefined, user ? 'message user' : 'message');
  const text = redact(message.text);
  item.append(element('h2', user ? 'Sen' : 'Oksoko'));
  if (user) item.append(element('p', text));
  else richText(item, text);
  return item;
}

function updateComposer() {
  const busy = Boolean(selecting || sending);
  editor.readOnly = busy;
  sendButton.disabled = busy || status?.status === 'setup_required' || !editor.value.trim();
}

function drawChat(scrollToEnd = false) {
  const activeSend = !selecting && sending?.key === draftKey() ? sending : null;
  const showThread = Boolean(current || selecting || activeSend);
  const transcript = byId('transcript');
  byId('current-title').textContent = settingsOpen ? 'Ayarlar'
    : workOpen ? 'İşler' : title(selecting ? chats.find(chat => chat.id === selecting.id) : current);
  byId('welcome').hidden = showThread;
  byId('examples').hidden = showThread;
  byId('chat-view').classList.toggle('in-conversation', showThread);
  transcript.hidden = !showThread;
  const thread = byId('thread');
  const messages = (selecting ? [] : current?.messages || []).map(messageNode);
  if (activeSend) messages.push(messageNode({role: 'user', text: activeSend.text}));
  if (selecting) messages.push(element('p', 'Sohbet açılıyor…'));
  thread.replaceChildren(...messages);
  byId('send-status').textContent = activeSend ? 'Yanıt bekleniyor…'
    : sending ? 'Başka bir sohbet yanıt bekliyor…'
    : status?.status === 'setup_required' ? 'Sohbet için önce bir hizmet kurulmalı.' : '';
  updateComposer();
  drawJobs();
  if (scrollToEnd && !settingsOpen) transcript.scrollTop = transcript.scrollHeight;
}

function showChat(focus = false) {
  settingsOpen = false;
  workOpen = false;
  setMenu(false);
  byId('settings').hidden = true;
  byId('work-view').hidden = true;
  byId('open-settings').removeAttribute('aria-current');
  byId('open-work').removeAttribute('aria-current');
  byId('chat-view').hidden = false;
  drawChat();
  drawHistory();
  if (focus) editor.focus();
}

function startNew() {
  drafts.delete(blankDraft);
  blankDraft = Symbol();
  current = null;
  selecting = null;
  restoreDraft();
  showChat(true);
}

function draftKey() {
  return current?.id ?? blankDraft;
}

function restoreDraft() {
  editor.value = drafts.get(draftKey()) || '';
  delete editor.dataset.prefilled;
  byId('chat-error').textContent = '';
}

async function openChat(id) {
  const owner = session;
  const selection = {id};
  selecting = selection;
  byId('chat-error').textContent = '';
  showChat(true);
  try {
    const data = await api(chatPath(id));
    if (owner !== session || selecting !== selection) return;
    current = data.chat;
    restoreDraft();
  } catch (error) {
    if (owner === session && selecting === selection) byId('chat-error').textContent = error.message;
  } finally {
    if (owner === session && selecting === selection) {
      selecting = null;
      drawChat(true);
      drawHistory();
    }
  }
}

function drawStatus() {
  const list = byId('providers');
  list.replaceChildren(...status.providers.map(name => element('li', redact(name))));
  list.hidden = !list.children.length;
  byId('service-status').textContent = status.status === 'ready'
    ? 'Kullanılacak hizmetler yapılandırıldı. Oksoko ilk mesajda bağlantıyı kontrol eder.'
    : 'Sohbet için önce Oksoko’nun kurulu olduğu cihazda bir yapay zekâ hizmetine giriş yapılmalı.';
}

async function refreshStatus() {
  const owner = session;
  const button = byId('refresh-status');
  button.disabled = true;
  byId('service-status').textContent = 'Durum denetleniyor…';
  try {
    const data = await api('/api/chat/status');
    if (owner !== session) return;
    status = data;
    drawStatus();
    drawChat();
  } catch (error) {
    if (owner === session) byId('service-status').textContent = error.message;
  } finally {
    if (owner === session) button.disabled = false;
  }
}

function newRequestId() {
  const bytes = crypto.getRandomValues(new Uint8Array(16));
  return Array.from(bytes, byte => byte.toString(16).padStart(2, '0')).join('');
}

function requestId(chatId, text) {
  let pending = retries.get(chatId);
  if (!pending) {
    pending = new Map();
    retries.set(chatId, pending);
  }
  if (!pending.has(text)) pending.set(text, newRequestId());
  return pending.get(text);
}

const workModes = {
  analysis: ['Analiz ekibi', 'Oksoko isteğini planlar, alt görevleri dağıtır ve tek sonuç sunar.'],
  auto: ['Oksoko seçsin', 'Oksoko, özet veya ekip çalışması gibi uygun bir akış seçer.'],
  council: ['Council', 'İki farklı ajan görüş bildirir. Oksoko görüşleri tek yanıtta toplar.'],
  court: ['Court', 'Üç farklı ajan gerekir. Biri yanıtlar, biri eleştirir, üçüncüsü değerlendirir.'],
  tournament: ['Tournament', 'Üç farklı ajan gerekir. İkisi çözüm hazırlar, üçüncüsü aynı ölçütlerle karşılaştırır.'],
  shadow: ['Shadow Agent', 'Oksoko mevcut iş ve sohbet bağlamındaki riskleri inceler.'],
  autopilot: ['Autopilot', 'Onayından sonra bu iş planlanan saatte bir kez çalışır.'],
};
const workStates = {
  awaiting_approval: 'Onay bekliyor', scheduled: 'Planlandı', queued: 'Sırada',
  running: 'Çalışıyor', canceling: 'Durduruluyor', succeeded: 'Tamamlandı',
  failed: 'Tamamlanamadı', paused_quota: 'Kota bekliyor', canceled: 'Durduruldu',
  interrupted: 'Yarıda kaldı', pending: 'Sırada', leased: 'Hazırlanıyor',
  needs_review: 'İnceleme gerekiyor', blocked: 'Başlatılamadı',
};
const pendingWorkStates = new Set(['awaiting_approval', 'scheduled', 'queued', 'running', 'canceling']);
const imageTypes = {png: 'image/png', jpg: 'image/jpeg', jpeg: 'image/jpeg', webp: 'image/webp'};
const dateFormat = new Intl.DateTimeFormat('tr-TR', {dateStyle: 'medium', timeStyle: 'short'});
const decimalFormat = new Intl.NumberFormat('tr-TR', {maximumFractionDigits: 2});
const workPath = id => '/api/work/' + encodeURIComponent(id);

function workDate(value) {
  const date = new Date(value);
  return Number.isFinite(date.getTime()) ? dateFormat.format(date) : '';
}

function workButton(text, action, jobId, primary = false) {
  const button = element('button', text, primary ? 'primary' : 'outline');
  button.type = 'button';
  button.dataset.workAction = action;
  button.dataset.workId = jobId;
  return button;
}

function workDetails(label, items) {
  const details = element('details');
  const list = element('ul');
  for (const item of items) list.append(element('li', redact(item)));
  details.append(element('summary', label), list);
  return details;
}

function jobCard(job, inChat) {
  const card = element('article', undefined, 'work-card');
  card.dataset.jobId = job.id;
  const head = element('header');
  const state = element('span', workStates[job.status] || 'Durum güncelleniyor', 'work-state');
  state.dataset.status = job.status;
  head.append(element('h2', redact(job.title)), state);
  card.append(head);
  const subtitle = [workModes[job.mode]?.[0] || 'İş', job.folder, job.run_at ? workDate(job.run_at) : '', job.attachment?.name];
  card.append(element('p', redact(subtitle.filter(Boolean).join(' · ')), 'work-muted'));
  if (job.error) card.append(element('p', redact(job.error), 'error'));
  if (job.steps.length) {
    card.append(workDetails('İlerleme', job.steps.map(step => [
      step.label, workStates[step.status] || step.status, step.provider,
    ].filter(Boolean).join(' · '))));
  }
  if (job.result) {
    const details = element('details');
    const report = element('div', undefined, 'message work-result');
    details.open = inChat;
    richText(report, redact(job.result));
    details.append(element('summary', 'Sonucu göster'), report);
    card.append(details);
  }
  if (job.verification.length) {
    card.append(workDetails('Sonuç kontrolü', job.verification.map(check => [
      check.label, check.passed === true ? 'Karşılandı' : check.passed === false ? 'Eksik' : 'Doğrulanmadı', check.detail,
    ].filter(Boolean).join(' · '))));
  }
  if (job.metrics.length || job.selection) {
    const lines = job.selection ? [job.selection] : [];
    for (const metric of job.metrics) {
      const values = [metric.provider, decimalFormat.format(metric.duration_seconds) + ' sn'];
      if (metric.tokens !== null) values.push(decimalFormat.format(metric.tokens) + ' token');
      if (metric.quota_points !== null) values.push('adım boyunca hesap kotasında ' + decimalFormat.format(metric.quota_points) + ' puan azalma');
      lines.push(values.join(' · '));
    }
    card.append(workDetails('Ajan ve kota ayrıntıları', lines));
  }
  const actions = element('div', undefined, 'work-actions');
  if (job.approval) actions.append(workButton('Zamanlamayı incele', 'approve', job.id, true));
  if (job.status === 'paused_quota') actions.append(workButton('Kota varsa sürdür', 'resume', job.id, true));
  if ((pendingWorkStates.has(job.status) && job.status !== 'canceling') || job.status === 'paused_quota') {
    actions.append(workButton('Durdur', 'cancel', job.id));
  }
  if (job.status === 'succeeded' && !job.share_state) actions.append(workButton('Telegram’da paylaş', 'share', job.id));
  if (job.share_state) {
    card.append(element('p', job.share_state === 'sent' ? 'Telegram’a gönderildi.' : 'Gönderimin sonucu bekleniyor veya doğrulanamadı.', 'work-muted'));
  }
  if (job.review && job.review.passed === null) {
    actions.append(workButton('Sonuç uygun', 'pass', job.id), workButton('Sonuç eksik', 'fail', job.id));
  } else if (job.review) {
    card.append(element('p', job.review.passed ? 'Sonucu uygun buldun.' : 'Sonucu eksik olarak işaretledin.', 'work-muted'));
  }
  if (!inChat) actions.append(workButton('Sohbeti aç', 'chat', job.id));
  if (actions.childElementCount) card.append(actions);
  return card;
}

function drawJobList(id, items, inChat) {
  const host = byId(id);
  const state = JSON.stringify(items);
  if (drawnJobs.get(id) === state) return;
  drawnJobs.set(id, state);
  const focus = host.contains(document.activeElement) ? document.activeElement.dataset : null;
  const openSections = new Map([...host.querySelectorAll('[data-job-id]')].map(card => [
    card.dataset.jobId, new Map([...card.querySelectorAll('details')].map(section => [section.querySelector('summary').textContent, section.open])),
  ]));
  const cards = items.map(job => {
    const card = jobCard(job, inChat);
    for (const section of card.querySelectorAll('details')) {
      const previous = openSections.get(job.id)?.get(section.querySelector('summary').textContent);
      if (previous !== undefined) section.open = previous;
    }
    return card;
  });
  host.replaceChildren(...cards);
  if (focus?.workId) {
    const replacement = [...host.querySelectorAll('[data-work-action]')].find(button =>
      button.dataset.workId === focus.workId && button.dataset.workAction === focus.workAction);
    replacement?.focus();
  }
}

function drawJobs() {
  const active = jobs.filter(job => pendingWorkStates.has(job.status)).length;
  byId('active-count').textContent = active ? String(active) : '';
  byId('active-count').hidden = !active;
  byId('work-summary').textContent = !jobs.length ? 'Henüz iş yok.' :
    active ? active + ' iş açık' : 'Açık iş yok.';
  drawJobList('work-list', jobs, false);
  const here = selecting ? [] : jobs.filter(job => current?.id === job.chat_id);
  drawJobList('chat-work', here, true);
  byId('chat-work').hidden = !here.length;
}

function jobPolling() {
  clearTimeout(workPoll);
  if (!session || document.hidden) return;
  const running = jobs.some(job => ['queued', 'running', 'canceling'].includes(job.status));
  const scheduled = jobs.some(job => job.status === 'scheduled');
  if (workOpen || running || scheduled) workPoll = setTimeout(refreshJobs, running ? 1200 : 7500);
}

async function refreshJobs() {
  const owner = session;
  if (!owner) return;
  clearTimeout(workPoll);
  const version = ++workVersion;
  try {
    const data = await api('/api/work', undefined, owner);
    if (owner !== session || version !== workVersion) return;
    jobs = data.jobs;
    drawJobs();
  } catch (error) {
    if (owner === session && workOpen) byId('work-note').textContent = error.message;
  } finally {
    if (owner === session) jobPolling();
  }
}

function showWork() {
  workOpen = true;
  settingsOpen = false;
  setMenu(false);
  byId('chat-view').hidden = true;
  byId('settings').hidden = true;
  byId('work-view').hidden = false;
  byId('open-work').setAttribute('aria-current', 'page');
  byId('open-settings').removeAttribute('aria-current');
  byId('current-title').textContent = 'İşler';
  byId('work-note').textContent = '';
  byId('work-title').focus();
  drawJobs();
  void refreshJobs();
}

function syncWorkMode() {
  const mode = byId('work-mode').value;
  byId('mode-detail').textContent = workModes[mode][1];
  byId('work-schedule').hidden = mode !== 'autopilot';
  byId('work-time').required = mode === 'autopilot';
  byId('work-submit').textContent = mode === 'autopilot' ? 'Onaya götür' : 'İşi başlat';
}

function requestWork(fromChat) {
  byId('work-form').reset();
  byId('work-form-note').textContent = '';
  byId('work-remove-file').hidden = true;
  workRequest = {
    chat: fromChat ? current?.id : null, sourceDraft: fromChat ? editor.value : null,
    signature: null, id: null, folderParent: '', folderLoading: false
  };
  byId('work-folder').replaceChildren(new Option('Klasör seçmeden devam et', ''));
  syncWorkFolder();
  byId('work-draft').value = workRequest.sourceDraft || '';
  syncWorkMode();
  byId('work-dialog').showModal();
  byId('work-draft').focus();
  void browseWorkFolders('');
}

function syncWorkFolder() {
  const selected = byId('work-folder').value;
  const parent = workRequest?.folderParent || '';
  byId('work-folder-up').hidden = !parent;
  byId('work-folder-down').hidden = !selected || selected === parent;
  byId('work-folder-path').textContent = selected
    ? redact(selected) + ' · Ajanlar uygun metin dosyalarını salt okunur inceleyebilir.'
    : '';
}

async function browseWorkFolders(parent, previous = '') {
  const owner = session;
  const request = workRequest;
  if (!owner || !request || request.folderLoading) return;
  const selector = byId('work-folder');
  request.folderLoading = true;
  selector.disabled = true;
  byId('work-folder-up').disabled = true;
  byId('work-folder-down').disabled = true;
  try {
    const data = await api('/api/work/folders?parent=' + encodeURIComponent(parent), undefined, owner);
    if (session !== owner || workRequest !== request) return;
    request.folderParent = data.parent;
    const options = [new Option('Klasör seçmeden devam et', '')];
    if (data.parent) options.push(new Option('Bu klasör · ' + redact(data.parent), data.parent));
    for (const item of data.folders) options.push(new Option(redact(item.name), item.path));
    selector.replaceChildren(...options);
    if (options.some(option => option.value === previous)) selector.value = previous;
    syncWorkFolder();
    if (!data.parent && !data.folders.length) {
      byId('work-folder-path').textContent = 'Sunucudaki proje klasörleri listesi boş.';
    }
  } catch (error) {
    if (session === owner && workRequest === request) byId('work-folder-path').textContent = error.message;
  } finally {
    if (workRequest === request) {
      request.folderLoading = false;
      selector.disabled = false;
      byId('work-folder-up').disabled = false;
      byId('work-folder-down').disabled = false;
    }
  }
}

async function workAttachment(file) {
  if (!file) return null;
  const suffix = file.name.split('.').at(-1).toLowerCase();
  const media = imageTypes[suffix];
  if (media) {
    if (file.size > 2000000) throw new Error('Görsel en fazla 2 MB olabilir.');
    const url = await new Promise((resolve, reject) => {
      const reader = new FileReader();
      reader.onload = () => resolve(reader.result);
      reader.onerror = () => reject(new Error('Görsel okunamadı.'));
      reader.readAsDataURL(file);
    });
    return {name: file.name, media_type: media, data: url.split(',')[1]};
  }
  if (!['txt', 'md', 'csv', 'json', 'log'].includes(suffix) || file.size > 20000) {
    throw new Error('20 KB’a kadar UTF-8 metin dosyası veya desteklenen bir görsel ekle.');
  }
  let text;
  try {
    text = new TextDecoder('utf-8', {fatal: true}).decode(await file.arrayBuffer());
  } catch {
    throw new Error('Bu dosya UTF-8 metin olarak okunamadı.');
  }
  return {name: file.name, text};
}

function updateJob(job) {
  workVersion++;
  const previous = jobs.findIndex(item => item.id === job.id);
  if (previous === -1) jobs.unshift(job);
  else jobs[previous] = job;
  drawJobs();
  jobPolling();
}

async function sendWork() {
  const owner = session;
  const request = workRequest;
  if (!owner || !request || workReady) return;
  const submit = byId('work-submit');
  workReady = request;
  submit.disabled = true;
  byId('work-close').disabled = true;
  byId('work-form-note').textContent = '';
  try {
    const data = {text: byId('work-draft').value.trim(), mode: byId('work-mode').value};
    const folder = byId('work-folder').value;
    if (folder) data.folder = folder;
    if (!data.text) throw new Error('İşi kendi kelimelerinle tarif et.');
    const attachment = await workAttachment(byId('work-file').files[0]);
    if (attachment) data.attachment = attachment;
    if (data.mode === 'autopilot') {
      const at = new Date(byId('work-time').value);
      if (!Number.isFinite(at.getTime())) throw new Error('Çalışma zamanı seç.');
      data.run_at = at.toISOString();
    }
    if (session !== owner) return;
    const signature = JSON.stringify(data);
    if (signature.includes(owner.key)) throw new Error('Erişim anahtarını iş isteğinden çıkar.');
    if (request.signature !== signature) {
      request.signature = signature;
      request.id = newRequestId();
    }
    data.request_id = request.id;
    const path = request.chat ? chatPath(request.chat) + '/work' : '/api/work';
    const {job} = await api(path, data, owner);
    if (session !== owner) return;
    byId('work-dialog').close();
    if (request.sourceDraft !== null && editor.value === request.sourceDraft) {
      drafts.delete(draftKey());
      editor.value = '';
    }
    updateJob(job);
    await openChat(job.chat_id);
    if (session === owner) {
      void refreshHistory();
      if (job.approval) showApproval(job);
    }
  } catch (error) {
    if (session === owner) byId('work-form-note').textContent = error.message;
  } finally {
    if (workReady === request) workReady = null;
    submit.disabled = false;
    byId('work-close').disabled = false;
  }
}

function showApproval(job, share) {
  const preview = byId('work-preview');
  byId('work-approval-note').textContent = '';
  if (share) {
    approval = {id: job.id, path: 'share/confirm', digest: share.digest};
    byId('work-approval-title').textContent = 'Gönderimi kontrol et';
    preview.replaceChildren(element('p', redact(share.destination) + ' · ' + redact(share.channel)),
      element('p', redact(share.message), 'work-preview-body'));
    byId('work-confirm').textContent = 'Telegram’a gönder';
  } else {
    approval = {id: job.id, path: 'approve', digest: job.approval.digest};
    byId('work-approval-title').textContent = 'Zamanlamayı kontrol et';
    preview.replaceChildren(element('p', workDate(job.run_at) + ' · Bir kez · Salt okunur'),
      element('p', redact(job.text), 'work-preview-body'),
      element('p', 'Panel o saatte kapalıysa ilk açılışta çalışır.', 'work-muted'));
    if (job.attachment) preview.append(element('p', redact(job.attachment.name), 'work-muted'));
    if (job.folder) preview.append(element('p', 'Klasör · ' + redact(job.folder), 'work-muted'));
    byId('work-confirm').textContent = 'Zamanlamayı onayla';
  }
  byId('work-approval').showModal();
  byId('work-approval-close').focus();
}

async function confirmWork() {
  const owner = session;
  const selected = approval;
  const button = byId('work-confirm');
  if (!owner || !selected || button.disabled) return;
  button.disabled = true;
  byId('work-approval-close').disabled = true;
  try {
    const {job} = await api(workPath(selected.id) + '/' + selected.path, {digest: selected.digest}, owner);
    if (owner !== session) return;
    updateJob(job);
    byId('work-approval').close();
    approval = null;
  } catch (error) {
    if (owner === session) byId('work-approval-note').textContent = error.message;
  } finally {
    button.disabled = false;
    byId('work-approval-close').disabled = false;
  }
}

async function jobAction(button) {
  const job = jobs.find(item => item.id === button.dataset.workId);
  const owner = session;
  if (!job || !owner) return;
  const errorBox = byId(workOpen ? 'work-note' : 'chat-error');
  errorBox.textContent = '';
  button.disabled = true;
  try {
    const action = button.dataset.workAction;
    if (action === 'chat') await openChat(job.chat_id);
    if (action === 'approve' && job.approval) showApproval(job);
    if (action === 'cancel') {
      const data = await api(workPath(job.id) + '/cancel', {}, owner);
      if (owner === session) updateJob(data.job);
    }
    if (action === 'resume') {
      const data = await api(workPath(job.id) + '/resume', {}, owner);
      if (owner === session) updateJob(data.job);
    }
    if (action === 'share') {
      const data = await api(workPath(job.id) + '/share', {}, owner);
      if (owner === session) showApproval(job, data.share);
    }
    if (['pass', 'fail'].includes(action) && job.review) {
      const data = await api(workPath(job.id) + '/review', {digest: job.review.digest, passed: action === 'pass'}, owner);
      if (owner === session) updateJob(data.job);
    }
  } catch (error) {
    if (owner === session) errorBox.textContent = error.message;
  } finally {
    button.disabled = false;
  }
}

async function submitMessage() {
  const text = editor.value.trim();
  if (!session || !text || sendButton.disabled) return;
  if (text.includes(session.key)) {
    byId('chat-error').textContent = 'Erişim anahtarını mesajdan çıkar.';
    editor.focus();
    return;
  }
  const owner = session;
  const originalKey = draftKey();
  const operation = {id: current?.id, key: originalKey, text};
  sending = operation;
  byId('chat-error').textContent = '';
  editor.focus();
  drawChat(true);
  let delivered = false;
  try {
    if (!operation.id) {
      const data = await api('/api/chats', {});
      if (owner !== session) return;
      operation.id = data.chat.id;
      operation.key = data.chat.id;
      if (!selecting && draftKey() === originalKey) current = data.chat;
      drafts.delete(originalKey);
      drafts.set(data.chat.id, text);
      void refreshHistory();
      drawChat(true);
      drawHistory();
    }
    const id = operation.id;
    const data = await api(chatPath(id) + '/messages', {text, request_id: requestId(id, text)});
    if (owner !== session) return;
    delivered = true;
    retries.get(id).delete(text);
    if (!retries.get(id).size) retries.delete(id);
    drafts.delete(id);
    if (selecting?.id === id || (!selecting && current?.id === id)) {
      selecting = null;
      current = data.chat;
      restoreDraft();
    }
    void refreshHistory();
  } catch (error) {
    if (owner === session && error.retryable && operation.id) {
      const pending = retries.get(operation.id);
      pending?.delete(text);
      if (pending?.size === 0) retries.delete(operation.id);
    }
    if (owner === session && !selecting && draftKey() === operation.key) {
      byId('chat-error').textContent = error.message;
    }
  } finally {
    if (owner === session) {
      const visible = !selecting && draftKey() === operation.key;
      sending = null;
      drawChat(visible);
      if (visible && delivered) {
        byId('send-status').textContent = 'Yanıt geldi.';
      }
    }
  }
}

async function unlock(key) {
  if (!keyPattern.test(key)) {
    byId('unlock-note').textContent = 'Geçerli bir erişim anahtarı gir.';
    keyField.focus();
    return;
  }
  const transferFocus = !locked.hidden;
  const owner = {key, controller: new AbortController()};
  session = owner;
  byId('unlock-button').disabled = true;
  byId('unlock-note').textContent = '';
  keyField.value = '';
  byId('checking').hidden = false;
  try {
    const data = await api('/api/chat/status');
    if (owner !== session) return;
    status = data;
    storedKey(key);
    locked.hidden = true;
    byId('checking').hidden = true;
    app.hidden = false;
    byId('refresh-status').disabled = false;
    drawStatus();
    showChat(transferFocus);
    void refreshHistory();
    void refreshJobs();
  } catch (error) {
    if (owner === session) setLocked(error.message);
  }
}

byId('unlock-form').addEventListener('submit', event => {
  event.preventDefault();
  if (!byId('unlock-button').disabled) void unlock(keyField.value.trim());
});

byId('composer').addEventListener('submit', event => {
  event.preventDefault();
  void submitMessage();
});
byId('open-work').addEventListener('click', showWork);
byId('start-work').addEventListener('click', () => requestWork(true));
byId('work-new').addEventListener('click', () => requestWork(false));
byId('work-mode').addEventListener('change', syncWorkMode);
byId('work-folder').addEventListener('change', syncWorkFolder);
byId('work-folder-down').addEventListener('click', () => {
  const path = byId('work-folder').value;
  if (path) void browseWorkFolders(path, path);
});
byId('work-folder-up').addEventListener('click', () => {
  const path = workRequest?.folderParent;
  if (path) void browseWorkFolders(path.split('/').slice(0, -1).join('/'), path);
});
byId('work-file').addEventListener('change', event => {
  byId('work-remove-file').hidden = !event.target.files.length;
});
byId('work-remove-file').addEventListener('click', () => {
  byId('work-file').value = '';
  byId('work-remove-file').hidden = true;
  byId('work-file').focus();
});
byId('work-close').addEventListener('click', () => byId('work-dialog').close());
byId('work-approval-close').addEventListener('click', () => byId('work-approval').close());
byId('work-confirm').addEventListener('click', confirmWork);
byId('work-dialog').addEventListener('cancel', event => {
  if (workReady) event.preventDefault();
});
byId('work-approval').addEventListener('cancel', event => {
  if (byId('work-confirm').disabled) event.preventDefault();
});
byId('work-form').addEventListener('submit', event => {
  event.preventDefault();
  void sendWork();
});
for (const id of ['work-list', 'chat-work']) {
  byId(id).addEventListener('click', event => {
    const button = event.target.closest('button[data-work-action]');
    if (button) void jobAction(button);
  });
}
document.addEventListener('visibilitychange', () => {
  if (document.hidden) clearTimeout(workPoll);
  else if (session) void refreshJobs();
});

editor.addEventListener('input', () => {
  delete editor.dataset.prefilled;
  drafts.set(draftKey(), editor.value);
  updateComposer();
});

editor.addEventListener('keydown', event => {
  if (event.key === 'Enter' && !event.shiftKey && !event.isComposing && event.keyCode !== 229) {
    event.preventDefault();
    if (editor.dataset.prefilled === 'true') sendButton.focus();
    else sendButton.click();
  }
});

byId('examples').addEventListener('click', event => {
  const example = event.target.closest('button[data-prompt]');
  if (!example || editor.readOnly) return;
  editor.value = example.dataset.prompt;
  editor.dataset.prefilled = 'true';
  drafts.set(draftKey(), editor.value);
  updateComposer();
  editor.focus();
});

menu.addEventListener('click', () => {
  const open = menu.getAttribute('aria-expanded') !== 'true';
  setMenu(open);
  if (open) byId('new-chat').focus();
});
document.addEventListener('keydown', event => {
  if (event.key === 'Escape' && !app.hidden && menu.getAttribute('aria-expanded') === 'true') {
    setMenu(false);
    menu.focus();
  }
});
mobile.addEventListener('change', () => {
  if (mobile.matches && byId('sidebar').contains(document.activeElement)) menu.focus();
  setMenu(false);
});

byId('new-chat').addEventListener('click', startNew);
byId('refresh-history').addEventListener('click', refreshHistory);
historyList.addEventListener('click', event => {
  const button = event.target.closest('button[data-chat-id]');
  if (button) void openChat(button.dataset.chatId);
});
byId('open-settings').addEventListener('click', () => {
  settingsOpen = true;
  workOpen = false;
  setMenu(false);
  byId('settings').hidden = false;
  byId('chat-view').hidden = true;
  byId('work-view').hidden = true;
  byId('open-work').removeAttribute('aria-current');
  byId('open-settings').setAttribute('aria-current', 'page');
  byId('current-title').textContent = 'Ayarlar';
  drawHistory();
  byId('settings-title').focus();
});
byId('refresh-status').addEventListener('click', refreshStatus);
byId('back-chat').addEventListener('click', () => showChat(true));
byId('lock').addEventListener('click', () => setLocked());
window.addEventListener('pageshow', event => {
  if (!event.persisted) return;
  const key = storedKey();
  if (session && key === session.key) {
    void refreshStatus();
    void refreshHistory();
    void refreshJobs();
  } else {
    setLocked('', false);
    if (keyPattern.test(key)) void unlock(key);
  }
});

const fragment = location.hash;
let initialKey = storedKey();
if (fragment.startsWith('#access=')) {
  history.replaceState(history.state, '', location.pathname + location.search);
  const candidate = fragment.slice('#access='.length);
  if (keyPattern.test(candidate)) initialKey = candidate;
}
if (keyPattern.test(initialKey)) void unlock(initialKey);
else setLocked('', false);
"""

CHAT_ASSETS = {
    "/": (_HTML.encode("utf-8"), "text/html; charset=utf-8"),
    "/theme.css": (THEME_CSS, "text/css; charset=utf-8"),
    "/chat.css": (_CSS.encode("utf-8"), "text/css; charset=utf-8"),
    "/chat.js": (_JS.encode("utf-8"), "application/javascript; charset=utf-8"),
}
