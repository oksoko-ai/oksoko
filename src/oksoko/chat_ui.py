"""Packaged assets for the project-free conversation screen."""

from oksoko.panel_i18n import UPDATE_CSS, localize_html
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
  <script src="/panel-i18n.js" defer></script>
  <script src="/chat.js" defer></script>
</head>
<body>
  <noscript><p data-i18n="panel.enable_js">{{panel.enable_js}}</p></noscript>
  <main id="locked" class="locked" hidden>
    <div class="brand"><img src="/oksoko-symbol.png" alt="" width="32" height="36"> Oksoko</div>
    <h1 data-i18n="panel.unlock_chat">{{panel.unlock_chat}}</h1>
    <form id="unlock-form">
      <label for="access-key" data-i18n="panel.access_key">{{panel.access_key}}</label>
      <p id="key-help" data-i18n="panel.access_help">{{panel.access_help}}</p>
      <input id="access-key" type="password" maxlength="64" required autocomplete="off"
         autocapitalize="none" spellcheck="false" aria-describedby="key-help">
      <button class="primary" id="unlock-button" data-i18n="panel.unlock">{{panel.unlock}}</button>
    </form>
    <p id="unlock-note" class="error" role="alert"></p>
  </main>
  <p id="checking" class="checking" role="status" hidden data-i18n="panel.checking_access">{{panel.checking_access}}</p>

  <div id="app" class="shell" hidden>
    <header class="top">
      <button id="menu" class="outline" type="button" aria-expanded="false"
         aria-controls="sidebar">{{panel.menu}}</button>
      <span id="current-title">{{panel.new_chat}}</span>
      <img class="top-mark" src="/oksoko-symbol.png" alt="Oksoko" width="24" height="28">
    </header>
    <aside id="sidebar" class="sidebar" data-i18n-aria-label="panel.sidebar" aria-label="{{panel.sidebar}}">
      <div class="brand"><img src="/oksoko-symbol.png" alt="" width="32" height="36"> Oksoko</div>
      <button id="new-chat" class="primary" type="button">
        <span aria-hidden="true">+</span> <span data-i18n="panel.new_chat">{{panel.new_chat}}</span>
      </button>
      <button id="open-work" class="outline" type="button"><span data-i18n="panel.jobs">{{panel.jobs}}</span> <span id="active-count" hidden></span></button>
      <nav class="history" aria-labelledby="history-title">
        <div class="history-head">
          <h2 id="history-title"><span data-i18n="panel.history">{{panel.history}}</span></h2>
          <button id="refresh-history" type="button" data-i18n-aria-label="panel.refresh_history" aria-label="{{panel.refresh_history}}" data-i18n="panel.refresh">{{panel.refresh}}</button>
        </div>
        <ul id="history-list"></ul>
        <p id="history-note" role="status"></p>
      </nav>
      <div class="side-foot">
        <button id="open-settings" type="button" data-i18n="panel.settings">{{panel.settings}}</button>
      </div>
    </aside>

    <main class="main">
      <section id="chat-view" class="chat" data-i18n-aria-label="panel.chat" aria-label="{{panel.chat}}">
        <div id="welcome" class="welcome column">
          <h1 data-i18n="panel.welcome">{{panel.welcome}}</h1>
          <p data-i18n="panel.welcome_help">{{panel.welcome_help}}</p>
        </div>
        <div id="transcript" class="transcript" hidden>
          <div id="thread" class="thread column" role="region" tabindex="0"
             data-i18n-aria-label="panel.messages" aria-label="{{panel.messages}}"></div>
          <div id="chat-work" class="column work-list" data-i18n-aria-label="panel.chat_jobs" aria-label="{{panel.chat_jobs}}" hidden></div>
        </div>
        <div class="compose-area">
          <div class="column">
            <form id="composer" class="composer">
              <label class="sr-only" for="draft" data-i18n="panel.your_message">{{panel.your_message}}</label>
              <textarea id="draft" rows="2" data-i18n-placeholder="panel.draft" placeholder="{{panel.draft}}"></textarea>
              <div class="compose-tools">
                <p id="send-status" role="status"></p>
                <button type="button" class="outline" id="start-work" data-i18n="panel.start_work">{{panel.start_work}}</button>
                <button class="primary" id="send"><span data-i18n="panel.send">{{panel.send}}</span> <span aria-hidden="true">↑</span></button>
              </div>
              <p id="chat-error" class="error" role="alert"></p>
            </form>
            <div id="examples" class="examples" role="group" data-i18n-aria-label="panel.examples" aria-label="{{panel.examples}}">
              <button type="button" class="outline"
                 data-i18n-data-prompt="panel.message_prompt" data-prompt="{{panel.message_prompt}}" data-i18n="panel.message_example">{{panel.message_example}}</button>
              <button type="button" class="outline"
                 data-i18n-data-prompt="panel.weekend_prompt" data-prompt="{{panel.weekend_prompt}}" data-i18n="panel.weekend_example">{{panel.weekend_example}}</button>
            </div>
          </div>
        </div>
      </section>

      <section id="work-view" class="settings work-view column" aria-labelledby="work-title" hidden>
        <header class="work-heading">
          <div><h1 id="work-title" tabindex="-1" data-i18n="panel.jobs">{{panel.jobs}}</h1><p id="work-summary" role="status"></p></div>
          <button id="work-new" type="button" class="primary" data-i18n="panel.new_job">{{panel.new_job}}</button>
        </header>
        <p id="work-note" class="error" role="alert"></p>
        <div id="work-list" class="work-list"></div>
      </section>

      <section id="settings" class="settings column" aria-labelledby="settings-title" hidden>
        <h1 id="settings-title" tabindex="-1" data-i18n="panel.settings">{{panel.settings}}</h1>
        <section class="setting">
          {preferences}
        </section>
        <section id="onboarding" class="setting onboarding" aria-labelledby="onboarding-title">
          <h2 id="onboarding-title"><span data-i18n="onboarding.title">{{onboarding.title}}</span></h2>
          <p data-i18n="onboarding.help">{{onboarding.help}}</p>
          <p class="note" data-i18n="onboarding.credentials">{{onboarding.credentials}}</p>
          <p id="onboarding-note" role="status"></p>
          <div id="onboarding-tools"></div>
          <fieldset id="onboarding-providers" hidden>
            <legend data-i18n="onboarding.providers">{{onboarding.providers}}</legend>
            <ul id="onboarding-provider-list"></ul>
            <button id="onboarding-verify" class="outline" type="button" data-i18n="onboarding.verify">{{onboarding.verify}}</button>
          </fieldset>
          <div id="onboarding-form" hidden>
            <label for="onboarding-policy" data-i18n="onboarding.routing_policy">{{onboarding.routing_policy}}</label>
            <select id="onboarding-policy"></select>
            <label for="onboarding-folder" data-i18n="onboarding.folder">{{onboarding.folder}}</label>
            <input id="onboarding-folder" type="text" maxlength="1024" autocomplete="off" spellcheck="false">
            <p class="note" data-i18n="onboarding.folder_help">{{onboarding.folder_help}}</p>
            <label for="onboarding-type" data-i18n="onboarding.workspace_type">{{onboarding.workspace_type}}</label>
            <select id="onboarding-type"></select>
            <label class="check"><input id="onboarding-preview" type="checkbox"> <span data-i18n="onboarding.integration_preview">{{onboarding.integration_preview}}</span></label>
            <button id="onboarding-plan" class="outline" type="button" data-i18n="onboarding.plan">{{onboarding.plan}}</button>
          </div>
          <div id="onboarding-review" hidden>
            <ul id="onboarding-changes"></ul>
            <p class="note" data-i18n="onboarding.native_unchanged">{{onboarding.native_unchanged}}</p>
            <p id="onboarding-digest" class="note" data-expert hidden></p>
            <pre id="onboarding-snippets" hidden></pre>
            <button id="onboarding-apply" type="button" data-i18n="onboarding.apply">{{onboarding.apply}}</button>
          </div>
          <button id="onboarding-check" class="outline" type="button" data-i18n="onboarding.check">{{onboarding.check}}</button>
        </section>
        <section class="setting" aria-labelledby="services-title">
          <h2 id="services-title"><span data-i18n="panel.services">{{panel.services}}</span></h2>
          <p id="service-status" role="status"></p>
          <div id="chat-expert" data-expert hidden></div>
          <button id="refresh-status" class="outline" type="button" data-i18n="panel.refresh_status">{{panel.refresh_status}}</button>
        </section>
        <section class="setting" aria-labelledby="projects-title">
          <h2 id="projects-title"><span data-i18n="panel.projects">{{panel.projects}}</span></h2>
          <a href="/projects"><span data-i18n="panel.open_projects">{{panel.open_projects}}</span></a>
        </section>
        <section class="setting" aria-labelledby="access-title">
          <h2 id="access-title"><span data-i18n="panel.access">{{panel.access}}</span></h2>
          <button id="lock" class="outline" type="button" data-i18n="panel.lock">{{panel.lock}}</button>
        </section>
        <button id="back-chat" type="button" data-i18n="panel.back_to_chat">{{panel.back_to_chat}}</button>
      </section>
    </main>
    <dialog id="work-dialog" class="work-dialog" aria-labelledby="work-dialog-title">
      <form id="work-form">
        <h1 id="work-dialog-title" data-i18n="panel.assign">{{panel.assign}}</h1>
        <label for="work-draft" data-i18n="panel.work_prompt">{{panel.work_prompt}}</label>
        <textarea id="work-draft" rows="4" data-i18n-placeholder="panel.work_example" placeholder="{{panel.work_example}}" required></textarea>
        <label for="work-mode" data-i18n="panel.workflow">{{panel.workflow}}</label>
        <select id="work-mode">
          <option value="analysis" data-i18n="workflow.analysis">{{workflow.analysis}}</option>
          <option value="auto" data-i18n="workflow.auto">{{workflow.auto}}</option>
          <option value="council" data-i18n="workflow.council">{{workflow.council}}</option>
          <option value="court" data-i18n="workflow.court">{{workflow.court}}</option>
          <option value="tournament" data-i18n="workflow.tournament">{{workflow.tournament}}</option>
          <option value="shadow" data-i18n="workflow.shadow">{{workflow.shadow}}</option>
          <option value="autopilot" data-i18n="workflow.autopilot">{{workflow.autopilot}}</option>
        </select>
        <p id="mode-detail" class="work-muted"></p>
        <label for="work-folder" data-i18n="panel.optional_folder">{{panel.optional_folder}}</label>
        <select id="work-folder" aria-describedby="work-folder-path">
          <option value="" data-i18n="panel.no_folder">{{panel.no_folder}}</option>
        </select>
        <div class="work-actions">
          <button id="work-folder-up" type="button" class="outline" hidden data-i18n="panel.parent_folder">{{panel.parent_folder}}</button>
          <button id="work-folder-down" type="button" class="outline" hidden data-i18n="panel.subfolders">{{panel.subfolders}}</button>
        </div>
        <p id="work-folder-path" class="work-muted" aria-live="polite"></p>
        <div id="work-schedule" hidden>
          <label for="work-time" data-i18n="panel.run_time">{{panel.run_time}}</label>
          <input type="datetime-local" id="work-time">
        </div>
        <div class="work-file">
          <label for="work-file" data-i18n="panel.optional_file">{{panel.optional_file}}</label>
          <input type="file" id="work-file" accept=".txt,.md,.csv,.json,.log,.png,.jpg,.jpeg,.webp">
          <button type="button" id="work-remove-file" class="outline" hidden data-i18n="panel.remove">{{panel.remove}}</button>
          <p class="work-muted" data-i18n="panel.attachment_help">{{panel.attachment_help}}</p>
        </div>
        <p id="work-form-note" class="error" role="alert"></p>
        <div class="work-actions">
          <button type="button" id="work-close" class="outline" data-i18n="panel.cancel">{{panel.cancel}}</button>
          <button type="submit" id="work-submit" class="primary">{{panel.start_job}}</button>
        </div>
      </form>
    </dialog>
    <dialog id="work-approval" class="work-dialog" aria-labelledby="work-approval-title">
      <h1 id="work-approval-title">{{approval.review_action}}</h1>
      <div id="work-preview"></div>
      <p id="work-approval-note" class="error" role="alert"></p>
      <div class="work-actions">
        <button type="button" id="work-approval-close" class="outline" data-i18n="panel.cancel">{{panel.cancel}}</button>
        <button type="button" id="work-confirm" class="primary">{{approval.confirm}}</button>
      </div>
    </dialog>
  </div>
  {update_dialog}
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
.onboarding .note { color: var(--muted); font-size: .86rem; }
.onboarding label, .onboarding select, .onboarding input[type="text"] { display: block; margin-top: .45rem; }
.onboarding select, .onboarding input[type="text"] { width: 100%; }
.onboarding label.check { display: flex; gap: .45rem; align-items: start; }
.onboarding fieldset { border: 1px solid var(--rule); border-radius: .7rem; margin: .6rem 0 0; padding: .5rem .8rem; }
.onboarding ul { margin: .3rem 0 0; padding-left: 1.2rem; }
.onboarding li { margin-block: .25rem; }
.onboarding pre { max-height: 14rem; overflow: auto; font-size: .78rem; white-space: pre-wrap; }
.onboarding [data-blocked] { color: var(--attention); }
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
let onboardingStatus = null;
let onboardingPlan = null;
const drafts = new Map();
const retries = new Map();
const drawnJobs = new Map();
let current = null;
let blankDraft = Symbol();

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
  menu.textContent = open ? t('panel.close_menu') : t('panel.menu');
}

function setLocked(message = '', focus = true) {
  session?.controller.abort();
  session = null;
  panelUpdates.reset();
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
  onboardingStatus = null;
  onboardingPlan = null;
  byId('onboarding-check').disabled = byId('onboarding-verify').disabled = byId('onboarding-plan').disabled = false;
  byId('onboarding-folder').value = '';
  byId('onboarding-provider-list').replaceChildren();
  drawOnboarding();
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
  byId('chat-expert').replaceChildren();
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
  if (target.origin !== location.origin) throw new Error(t('error.target'));
  // Fetch in CORS mode keeps the Origin on POST even with Referrer-Policy: no-referrer.
  const options = {
    headers: {Authorization: 'Bearer ' + owner.key, ...panelLocale.headers()},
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
    throw new Error(t('error.unreachable'));
  }
  if (response.status === 401) {
    if (owner === session) setLocked(t('error.check_key'));
    throw new Error(t('error.access_required'));
  }
  const data = await response.json().catch(() => null);
  if (!response.ok || !data) {
    const message = typeof data?.error === 'string' && data.error
      ? redact(data.error, owner.key) : t('error.action');
    const error = new Error(message);
    error.retryable = data?.retryable === true;
    throw error;
  }
  return data;
}

function title(chat) {
  return chat?.title ? redact(chat.title) : t('panel.new_chat');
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
  note.textContent = t('panel.loading');
  try {
    const data = await api('/api/chats');
    if (owner !== session || version !== historyVersion) return;
    chats = data.chats;
    drawHistory();
    note.textContent = chats.length ? '' : t('panel.empty_chat_history');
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
  item.append(element('h2', user ? t('panel.you') : 'Oksoko'));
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
  byId('current-title').textContent = settingsOpen ? t('panel.settings')
    : workOpen ? t('panel.jobs') : title(selecting ? chats.find(chat => chat.id === selecting.id) : current);
  byId('welcome').hidden = showThread;
  byId('examples').hidden = showThread;
  byId('chat-view').classList.toggle('in-conversation', showThread);
  transcript.hidden = !showThread;
  const thread = byId('thread');
  const messages = (selecting ? [] : current?.messages || []).map(messageNode);
  if (activeSend) messages.push(messageNode({role: 'user', text: activeSend.text}));
  if (selecting) messages.push(element('p', t('panel.opening_chat')));
  thread.replaceChildren(...messages);
  byId('send-status').textContent = activeSend ? t('panel.awaiting_reply')
    : sending ? t('panel.other_chat_waiting')
    : status?.status === 'setup_required' ? t('panel.setup_chat') : '';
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
  byId('service-status').textContent = status.status === 'ready'
    ? t('panel.chat_ready')
    : t('panel.chat_sign_in');
}

async function refreshStatus() {
  const owner = session;
  const button = byId('refresh-status');
  button.disabled = true;
  byId('service-status').textContent = t('panel.checking_status');
  try {
    const data = await api('/api/chat/status');
    if (owner !== session) return;
    status = data;
    drawStatus();
    drawChat();
    void refreshExpert();
  } catch (error) {
    if (owner === session) byId('service-status').textContent = error.message;
  } finally {
    if (owner === session) button.disabled = false;
  }
}

async function refreshExpert() {
  const owner = session;
  const catalog = panelLocale.catalog;
  const host = byId('chat-expert');
  if (!owner || !settingsOpen || !panelLocale.expert) return;
  try {
    const data = await api('/api/quota', undefined, owner);
    if (owner === session && catalog === panelLocale.catalog) panelLocale.renderExpert(host, data.expert);
  } catch (error) {
    if (owner === session && catalog === panelLocale.catalog) host.textContent = error.message;
  }
}

function onboardingReason(item) {
  return item.admitted ? t('onboarding.admitted') : t('onboarding.reason.' + item.reason, {}, item.reason);
}

function fillSelect(select, values, selected) {
  select.replaceChildren(...values.map(value => {
    const option = element('option', value);
    option.value = value;
    option.selected = value === selected;
    return option;
  }));
}

function drawOnboarding() {
  const data = onboardingStatus;
  const tools = byId('onboarding-tools');
  tools.replaceChildren();
  byId('onboarding-providers').hidden = byId('onboarding-form').hidden = !data;
  if (!data) return;
  const toolList = element('ul', '');
  for (const [name, tool] of Object.entries(data.setup_check.tools)) {
    toolList.append(element('li', name + ' · ' + t(tool.status === 'found' ? 'onboarding.found' : 'onboarding.missing')));
  }
  tools.append(element('p', t('onboarding.tools')), toolList,
    element('p', t(data.workspace_ready ? 'onboarding.workspace_ready' : 'onboarding.workspace_missing')));
  const list = byId('onboarding-provider-list');
  const initialized = list.childElementCount > 0;
  const checked = new Set([...list.querySelectorAll('input:checked')].map(input => input.value));
  list.replaceChildren();
  for (const item of data.providers) {
    const row = element('li', '');
    const label = element('label', '');
    label.className = 'check';
    const box = document.createElement('input');
    box.type = 'checkbox';
    box.value = item.name;
    box.disabled = ['unknown_profile', 'disabled', 'discovery_only'].includes(item.reason);
    box.checked = !box.disabled && (initialized ? checked.has(item.name) : item.allowed);
    label.append(box, element('span', item.name + ' · ' + onboardingReason(item)));
    if (!item.admitted) label.dataset.blocked = '';
    const hint = element('p', t(item.sign_in.key) + (item.sign_in.command ? ' (' + item.sign_in.command + ')' : ''));
    hint.className = 'note';
    row.append(label, hint);
    list.append(row);
  }
  const policy = byId('onboarding-policy');
  fillSelect(policy, data.routing_policies, policy.value || data.routing_policy);
  const kind = byId('onboarding-type');
  fillSelect(kind, data.workspace_types, kind.value || 'development');
  drawOnboardingPlan();
}

function drawOnboardingPlan() {
  const plan = onboardingPlan;
  byId('onboarding-review').hidden = !plan;
  if (!plan) return;
  const changes = byId('onboarding-changes');
  const items = [];
  const join = values => values.join(', ') || '—';
  items.push(t('onboarding.change_providers', {before: join(plan.changes.allowed_providers.before),
                                              after: join(plan.changes.allowed_providers.after)}));
  items.push(t('onboarding.change_policy', plan.changes.routing_policy));
  if (plan.workspace) {
    items.push(t(plan.workspace.action === 'register' ? 'onboarding.change_register' : 'onboarding.change_update',
                 {folder: plan.workspace.folder}));
  } else {
    items.push(t('onboarding.change_global'));
  }
  changes.replaceChildren(...items.map(text => element('li', text)));
  for (const blocker of plan.blockers) {
    const item = element('li', (blocker.provider ? blocker.provider + ' · ' : '')
      + t('onboarding.reason.' + blocker.reason, {}, blocker.reason));
    item.dataset.blocked = '';
    changes.append(item);
  }
  byId('onboarding-digest').textContent = t('onboarding.digest') + ' · ' + plan.digest;
  byId('onboarding-digest').hidden = !panelLocale.expert;
  const snippets = byId('onboarding-snippets');
  snippets.hidden = !plan.integration_preview;
  snippets.textContent = plan.integration_preview ? JSON.stringify(plan.integration_preview, null, 2) : '';
  byId('onboarding-apply').disabled = plan.blockers.length > 0;
  byId('onboarding-note').textContent = t(plan.blockers.length ? 'onboarding.plan_blocked' : 'onboarding.plan_ready');
}

async function refreshOnboarding() {
  const owner = session;
  if (!owner || !settingsOpen) return;
  const button = byId('onboarding-check');
  if (button.disabled) return;
  button.disabled = true;
  byId('onboarding-note').textContent = t('onboarding.checking');
  try {
    const data = await api('/api/onboarding/status', undefined, owner);
    if (owner !== session) return;
    onboardingStatus = data;
    onboardingPlan = null;
    byId('onboarding-note').textContent = '';
    drawOnboarding();
  } catch (error) {
    if (owner === session) byId('onboarding-note').textContent = error.message;
  } finally {
    if (owner === session) button.disabled = false;
  }
}

function selectedOnboardingProviders() {
  return [...byId('onboarding-provider-list').querySelectorAll('input:checked')].map(input => input.value);
}

async function verifyOnboarding() {
  const owner = session;
  const checkButton = byId('onboarding-check');
  if (!owner || !onboardingStatus || checkButton.disabled) return;
  const providers = selectedOnboardingProviders();
  const note = byId('onboarding-note');
  if (!providers.length) {
    note.textContent = t('onboarding.select_provider');
    return;
  }
  const button = byId('onboarding-verify');
  const planButton = byId('onboarding-plan');
  checkButton.disabled = button.disabled = planButton.disabled = true;
  onboardingPlan = null;
  drawOnboardingPlan();
  note.textContent = t('onboarding.verifying');
  try {
    const requestId = newRequestId();
    const data = await api('/api/onboarding/verify', {providers, request_id: requestId}, owner);
    if (owner !== session) return;
    if (data.request_id !== requestId) throw new Error(t('error.action'));
    if (data.status !== 'timed_out') {
      const results = new Map(data.providers.map(item => [item.name, item]));
      onboardingStatus.providers = onboardingStatus.providers.map(item => ({...item, ...results.get(item.name)}));
      drawOnboarding();
    }
    const message = data.status === 'timed_out' ? 'onboarding.verification_timeout'
      : data.status === 'verified' ? 'onboarding.verified' : 'onboarding.verification_blocked';
    note.textContent = t(message) + ' ' + t('onboarding.verification_detail', {
      stage: t('onboarding.stage.' + data.stage), milliseconds: data.elapsed_ms
    });
  } catch (error) {
    if (owner === session) note.textContent = error.message;
  } finally {
    if (owner === session) checkButton.disabled = button.disabled = planButton.disabled = false;
  }
}

function onboardingRequest() {
  const request = {
    providers: selectedOnboardingProviders(),
    routing_policy: byId('onboarding-policy').value,
    integration_preview: byId('onboarding-preview').checked
  };
  const folder = byId('onboarding-folder').value.trim();
  if (folder) request.workspace = {folder, workspace_type: byId('onboarding-type').value};
  return request;
}

async function planOnboarding() {
  const owner = session;
  const request = onboardingRequest();
  if (!request.providers.length) {
    byId('onboarding-note').textContent = t('onboarding.select_provider');
    return;
  }
  const button = byId('onboarding-plan');
  const verifyButton = byId('onboarding-verify');
  button.disabled = verifyButton.disabled = true;
  try {
    const data = await api('/api/onboarding/plan', request, owner);
    if (owner !== session || JSON.stringify(request) !== JSON.stringify(onboardingRequest())) return;
    onboardingPlan = data.plan;
    drawOnboardingPlan();
  } catch (error) {
    if (owner === session) byId('onboarding-note').textContent = error.message;
  } finally {
    if (owner === session) button.disabled = verifyButton.disabled = false;
  }
}

async function applyOnboarding() {
  const owner = session;
  const plan = onboardingPlan;
  if (!plan || plan.blockers.length) return;
  const button = byId('onboarding-apply');
  button.disabled = true;
  try {
    await api('/api/onboarding/complete', {plan: plan.request, digest: plan.digest, approved: true}, owner);
    if (owner !== session) return;
    await refreshOnboarding();
    byId('onboarding-note').textContent = t('onboarding.applied');
  } catch (error) {
    if (owner === session) {
      byId('onboarding-note').textContent = error.message;
      button.disabled = false;
    }
  }
}

function redrawPreferences() {
  drawOnboarding();
  drawnJobs.clear();
  setMenu(menu.getAttribute('aria-expanded') === 'true');
  syncWorkMode();
  drawStatus();
  drawHistory();
  drawChat();
  if (!chats.length) byId('history-note').textContent = t('panel.empty_chat_history');
  void refreshJobs();
  void refreshExpert();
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

const pendingWorkStates = new Set(['awaiting_approval', 'scheduled', 'queued', 'running', 'canceling']);
const imageTypes = {png: 'image/png', jpg: 'image/jpeg', jpeg: 'image/jpeg', webp: 'image/webp'};
const workPath = id => '/api/work/' + encodeURIComponent(id);
const workflowNames = {council: 'Council', court: 'Court', tournament: 'Tournament',
  shadow: 'Shadow Agent', autopilot: 'Autopilot'};

function workflowLabel(mode) {
  const label = t('workflow.' + mode, {}, t('panel.job'));
  return panelLocale.expert && workflowNames[mode] ? label + ' · ' + workflowNames[mode] : label;
}

function workDate(value) {
  const date = new Date(value);
  return Number.isFinite(date.getTime()) ? panelLocale.date(date) : '';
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

function attributionFields(row) {
  const unavailable = t('panel.attribution_unavailable');
  return [
    t('panel.agent_profile') + ' · ' + (row.profile || unavailable),
    t('panel.model') + ' · ' + (row.model || unavailable),
    t('panel.effort') + ' · ' + (row.effort || unavailable),
    row.tokens == null ? t('panel.tokens_unavailable')
      : t('panel.tokens', {value: panelLocale.number(row.tokens)}),
  ];
}

function attributionRow(row) {
  const label = row.subtask ? t('phase.child', {count: row.subtask}) : t('panel.coordinator');
  const item = element('li', redact([label, ...attributionFields(row)].join(' · ')));
  const attempts = row.attempts.map(attempt => [
    t('panel.attempt_number', {number: panelLocale.number(attempt.number)}),
    attempt.provider_switch ? t('panel.retry_provider_switch') : attempt.retry && t('panel.attempt_retry'),
    t('status.' + attempt.status, {}, t('status.unknown')),
    ...attributionFields(attempt),
  ].filter(Boolean).join(' · '));
  item.append(attempts.length ? workDetails(t('panel.launched_attempts'), attempts)
    : element('p', t('panel.no_launched_attempts')));

  const quota = row.account_quota.flatMap(account => {
    const fields = [account.profile];
    if (!account.windows.length) return [[...fields, t('panel.no_windows')].join(' · ')];
    const observed = workDate(account.observed_at);
    if (observed) fields.push(t('panel.quota_observed', {date: observed}));
    return account.windows.map(window => {
      const unavailable = t('panel.attribution_unavailable');
      return [
        ...fields, panelLocale.quotaName(window.name || unavailable),
        window.remaining_pct == null ? t('panel.remaining_unavailable')
          : t('panel.remaining', {percent: panelLocale.percent(window.remaining_pct)}),
        window.reset_at ? t('panel.recorded_reset', {date: workDate(window.reset_at)})
          : t('panel.reset_unavailable'),
        window.stale && t('quota.stale'),
      ].filter(Boolean).join(' · ');
    });
  });
  item.append(workDetails(t('panel.cached_account_quota'), quota.length ? quota : [t('panel.no_windows')]));
  return item;
}

function teamAttribution(jobId) {
  const details = element('details');
  const content = element('div');
  details.append(element('summary', t('panel.execution_details')), content);
  let loading = false;
  let loaded = false;
  details.addEventListener('toggle', async () => {
    const owner = session;
    if (!details.open || !owner || loading || loaded) return;
    loading = true;
    content.textContent = t('panel.loading');
    try {
      const {attribution} = await api(workPath(jobId) + '?include=attribution', undefined, owner);
      if (owner !== session || !details.isConnected) return;
      const list = element('ul');
      for (const row of attribution) list.append(attributionRow(row));
      content.replaceChildren(list.childElementCount ? list : element('p', t('panel.attribution_unavailable')));
      loaded = true;
    } catch (error) {
      if (owner === session) content.textContent = error.message;
    } finally {
      loading = false;
    }
  });
  return details;
}

function jobCard(job, inChat) {
  const card = element('article', undefined, 'work-card');
  card.dataset.jobId = job.id;
  const head = element('header');
  const state = element('span', t('status.' + job.status, {}, t('status.unknown')), 'work-state');
  state.dataset.status = job.status;
  head.append(element('h2', redact(job.title)), state);
  card.append(head);
  const subtitle = [workflowLabel(job.mode), job.folder, job.run_at ? workDate(job.run_at) : '', job.attachment?.name];
  card.append(element('p', redact(subtitle.filter(Boolean).join(' · ')), 'work-muted'));
  if (job.error) card.append(element('p', redact(job.error), 'error'));
  if (job.steps.length) {
    card.append(workDetails(t('panel.progress'), job.steps.map(step => [
      step.label, t('status.' + step.status, {}, step.status), panelLocale.expert && step.provider,
    ].filter(Boolean).join(' · '))));
  }
  if (job.result) {
    const details = element('details');
    const report = element('div', undefined, 'message work-result');
    details.open = inChat;
    richText(report, redact(job.result));
    details.append(element('summary', t('panel.show_result')), report);
    card.append(details);
  }
  if (job.steps.find(step => step.phase === 'team')?.status === 'succeeded') {
    card.append(teamAttribution(job.id));
  }
  if (panelLocale.expert && job.verification.length) {
    card.append(workDetails(t('panel.verification'), job.verification.map(check => [
      check.label, check.passed === true ? t('panel.passed') : check.passed === false
        ? t('panel.failed_check') : t('panel.unverified'), check.provider, check.detail,
    ].filter(Boolean).join(' · '))));
  }
  if (panelLocale.expert && (job.metrics.length || job.selection)) {
    const lines = job.selection ? [job.selection] : [];
    for (const metric of job.metrics) {
      const values = [t('phase.' + metric.stage, {}, metric.stage), metric.provider,
        t('panel.seconds', {value: panelLocale.number(metric.duration_seconds)})];
      if (metric.model) values.push(t('panel.model') + ' · ' + metric.model);
      if (metric.effort) values.push(t('panel.effort') + ' · ' + metric.effort);
      if (metric.tokens !== null) values.push(t('panel.tokens', {value: panelLocale.number(metric.tokens)}));
      if (metric.quota_points !== null) values.push(t('panel.quota_points', {value: panelLocale.number(metric.quota_points)}));
      lines.push(values.join(' · '));
    }
    card.append(workDetails(t('panel.agent_details'), lines));
  }
  const actions = element('div', undefined, 'work-actions');
  if (job.approval) actions.append(workButton(t('approval.review_schedule'), 'approve', job.id, true));
  if (job.status === 'paused_quota') actions.append(workButton(t('panel.resume'), 'resume', job.id, true));
  if ((pendingWorkStates.has(job.status) && job.status !== 'canceling') || job.status === 'paused_quota') {
    actions.append(workButton(t('panel.stop'), 'cancel', job.id));
  }
  if (job.status === 'succeeded' && !job.share_state) actions.append(workButton(t('panel.share'), 'share', job.id));
  if (job.share_state) {
    card.append(element('p', job.share_state === 'sent' ? t('panel.share_sent') : t('panel.share_unknown'), 'work-muted'));
  }
  if (job.review && job.review.passed === null) {
    actions.append(workButton(t('panel.accept_result'), 'pass', job.id), workButton(t('panel.reject_result'), 'fail', job.id));
  } else if (job.review) {
    card.append(element('p', job.review.passed ? t('panel.accepted_result') : t('panel.rejected_result'), 'work-muted'));
  }
  if (!inChat) actions.append(workButton(t('panel.open_chat'), 'chat', job.id));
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
  byId('work-summary').textContent = !jobs.length ? t('panel.no_jobs') :
    active ? t('panel.open_job_count', {count: active}) : t('panel.no_open_jobs');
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
  byId('current-title').textContent = t('panel.jobs');
  byId('work-note').textContent = '';
  byId('work-title').focus();
  drawJobs();
  void refreshJobs();
}

function syncWorkMode() {
  const options = byId('work-mode');
  const mode = options.value;
  for (const option of options.options) option.textContent = workflowLabel(option.value);
  byId('mode-detail').textContent = t('workflow.' + mode + '_help');
  byId('work-schedule').hidden = mode !== 'autopilot';
  byId('work-time').required = mode === 'autopilot';
  byId('work-submit').textContent = mode === 'autopilot' ? t('approval.request_approval') : t('panel.start_job');
}

function requestWork(fromChat) {
  byId('work-form').reset();
  byId('work-form-note').textContent = '';
  byId('work-remove-file').hidden = true;
  workRequest = {
    chat: fromChat ? current?.id : null, sourceDraft: fromChat ? editor.value : null,
    signature: null, id: null, folderParent: '', folderLoading: false
  };
  byId('work-folder').replaceChildren(new Option(t('panel.no_folder'), ''));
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
    ? redact(selected) + ' · ' + t('panel.folder_read_only')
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
    const options = [new Option(t('panel.no_folder'), '')];
    if (data.parent) options.push(new Option(t('panel.current_folder') + ' · ' + redact(data.parent), data.parent));
    for (const item of data.folders) options.push(new Option(redact(item.name), item.path));
    selector.replaceChildren(...options);
    if (options.some(option => option.value === previous)) selector.value = previous;
    syncWorkFolder();
    if (!data.parent && !data.folders.length) {
      byId('work-folder-path').textContent = t('panel.no_folders');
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
    if (file.size > 2000000) throw new Error(t('error.image_size'));
    const url = await new Promise((resolve, reject) => {
      const reader = new FileReader();
      reader.onload = () => resolve(reader.result);
      reader.onerror = () => reject(new Error(t('error.image_read')));
      reader.readAsDataURL(file);
    });
    return {name: file.name, media_type: media, data: url.split(',')[1]};
  }
  if (!['txt', 'md', 'csv', 'json', 'log'].includes(suffix) || file.size > 20000) {
    throw new Error(t('error.file_size'));
  }
  let text;
  try {
    text = new TextDecoder('utf-8', {fatal: true}).decode(await file.arrayBuffer());
  } catch {
    throw new Error(t('error.file_encoding'));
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
    if (!data.text) throw new Error(t('error.missing_work'));
    const attachment = await workAttachment(byId('work-file').files[0]);
    if (attachment) data.attachment = attachment;
    if (data.mode === 'autopilot') {
      const at = new Date(byId('work-time').value);
      if (!Number.isFinite(at.getTime())) throw new Error(t('error.missing_time'));
      data.run_at = at.toISOString();
    }
    if (session !== owner || workRequest !== request) return;
    const signature = JSON.stringify(data);
    if (signature.includes(owner.key)) throw new Error(t('error.key_in_work'));
    if (!await panelUpdates.confirmSubmission() || session !== owner || workRequest !== request) return;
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
    byId('work-approval-title').textContent = t('approval.review_share');
    preview.replaceChildren(element('p', redact(share.destination) + ' · ' + redact(share.channel)),
      element('p', redact(share.message), 'work-preview-body'));
    byId('work-confirm').textContent = t('approval.send_telegram');
  } else {
    approval = {id: job.id, path: 'approve', digest: job.approval.digest};
    byId('work-approval-title').textContent = t('approval.schedule_title');
    preview.replaceChildren(element('p', workDate(job.run_at) + ' · ' + t('approval.schedule_scope')),
      element('p', redact(job.text), 'work-preview-body'),
      element('p', t('approval.schedule_closed'), 'work-muted'));
    if (job.attachment) preview.append(element('p', redact(job.attachment.name), 'work-muted'));
    if (job.folder) preview.append(element('p', t('panel.folder') + ' · ' + redact(job.folder), 'work-muted'));
    byId('work-confirm').textContent = t('approval.confirm_schedule');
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
    byId('chat-error').textContent = t('error.key_in_message');
    editor.focus();
    return;
  }
  const owner = session;
  const originalKey = draftKey();
  const operation = {id: current?.id, key: originalKey, text};
  sending = operation;
  byId('chat-error').textContent = '';
  updateComposer();
  let delivered = false;
  try {
    if (!await panelUpdates.confirmSubmission() || owner !== session) return;
    editor.focus();
    drawChat(true);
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
        byId('send-status').textContent = t('panel.reply_received');
      }
    }
  }
}

async function unlock(key) {
  if (!keyPattern.test(key)) {
    byId('unlock-note').textContent = t('error.invalid_key');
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
    const preferences = await api('/api/ui/preferences');
    if (owner !== session) return;
    panelLocale.apply(preferences);
    const data = await api('/api/chat/status');
    if (owner !== session) return;
    status = data;
    storedKey(key);
    locked.hidden = true;
    byId('checking').hidden = true;
    app.hidden = false;
    byId('refresh-status').disabled = false;
    void panelUpdates.start(path => api(path, undefined, owner));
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
  byId('current-title').textContent = t('panel.settings');
  drawHistory();
  byId('settings-title').focus();
  void refreshExpert();
  if (!onboardingStatus) void refreshOnboarding();
});
byId('refresh-status').addEventListener('click', refreshStatus);
byId('onboarding-check').addEventListener('click', refreshOnboarding);
byId('onboarding-verify').addEventListener('click', verifyOnboarding);
byId('onboarding-plan').addEventListener('click', planOnboarding);
byId('onboarding-apply').addEventListener('click', applyOnboarding);
for (const id of ['onboarding-policy', 'onboarding-folder', 'onboarding-type', 'onboarding-preview']) {
  byId(id).addEventListener('change', () => { onboardingPlan = null; drawOnboardingPlan(); });
}
byId('onboarding-provider-list').addEventListener('change', () => { onboardingPlan = null; drawOnboardingPlan(); });
byId('back-chat').addEventListener('click', () => showChat(true));
byId('lock').addEventListener('click', () => setLocked());
panelLocale.bind(api, redrawPreferences, () => session);
window.addEventListener('pageshow', event => {
  if (!event.persisted) return;
  const key = storedKey();
  if (session && key === session.key) {
    const owner = session;
    void api('/api/ui/preferences').then(preferences => {
      if (owner !== session || (preferences.lang === panelLocale.language && preferences.mode === panelLocale.mode)) return;
      panelLocale.apply(preferences);
      redrawPreferences();
    }).catch(() => {});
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
    "/": (localize_html(_HTML), "text/html; charset=utf-8"),
    "/theme.css": (THEME_CSS, "text/css; charset=utf-8"),
    "/chat.css": (_CSS.encode("utf-8") + UPDATE_CSS, "text/css; charset=utf-8"),
    "/chat.js": (_JS.encode("utf-8"), "application/javascript; charset=utf-8"),
}
