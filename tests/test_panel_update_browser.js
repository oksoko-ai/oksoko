'use strict';

// Pipe the browser assets as a JSON array into this test with Node.js.
// PYTHONPATH=src python3 -B -c 'import json; from oksoko.panel_i18n import BROWSER_I18N; from oksoko.chat_ui import CHAT_ASSETS; from oksoko.web_ui import JS; print(json.dumps([s.decode() for s in (BROWSER_I18N[0], CHAT_ASSETS["/chat.js"][0], JS)]))' | node tests/test_panel_update_browser.js
const assert = require('node:assert/strict');
const {readFileSync} = require('node:fs');
const test = require('node:test');
const vm = require('node:vm');

const assets = JSON.parse(readFileSync(0, 'utf8')).map(source => new vm.Script(source));

function browser(application, storage = new Map()) {
  const nodes = new Map();
  function element(id) {
    if (!nodes.has(id)) {
      nodes.set(id, {
        value: '', dataset: {}, files: [], options: [], handlers: {},
        classList: {toggle() {}}, addEventListener(name, handler) { this.handlers[name] = handler; },
        showModal() { this.open = true; }, close() { this.open = false; }, focus() {},
        replaceChildren() {}, removeAttribute() {}, setAttribute() {}, reset() {},
        contains: () => false, querySelectorAll: () => [],
      });
    }
    return nodes.get(id);
  }
  const context = vm.createContext({
    document: {getElementById: element, querySelectorAll: () => [], addEventListener() {}},
    window: {addEventListener() {}, matchMedia: () => ({addEventListener() {}})},
    sessionStorage: {getItem: key => storage.get(key), setItem: (key, value) => storage.set(key, value),
      removeItem: key => storage.delete(key)},
    location: {hash: ''}, clearTimeout, AbortController, confirm: () => true,
  });
  assets[0].runInContext(context);
  if (application) assets[application].runInContext(context);
  return {context, element, run: source => vm.runInContext(source, context)};
}

const available = {
  status: 'available', current_version: '0.4.8', latest_version: '0.4.9', apply_supported: false,
  release_url: 'https://github.com/oksoko-ai/oksoko/releases/tag/v0.4.9',
};
const tick = () => new Promise(resolve => setImmediate(resolve));

async function check(page, status = available) {
  page.context.readStatus = async () => status;
  await page.run('panelUpdates.start(readStatus)');
}

test('status checks run in the background and refresh only once across Panel pages', async () => {
  const storage = new Map();
  const first = browser(0, storage);
  const calls = [];
  let refreshed;
  first.context.readStatus = path => {
    calls.push(path);
    return path.includes('?') ? new Promise(resolve => { refreshed = resolve; }) : {status: 'unknown'};
  };
  const checking = first.run('panelUpdates.start(readStatus)');
  assert.equal(first.run('panelUpdates.confirmSubmission()'), true);
  await tick();
  assert.equal(first.run('panelUpdates.confirmSubmission()'), true);
  refreshed(available);
  await checking;
  const result = first.run('panelUpdates.confirmSubmission()');
  first.element('update-instructions').onclick();
  assert.equal(first.element('update-details').hidden, false);
  assert.equal(first.element('update-local').dataset.i18n, 'update.manual');
  first.element('update-back').onclick();
  assert.equal(await result, false);

  const second = browser(0, storage);
  second.context.readStatus = async path => { calls.push(path); return available; };
  await second.run('panelUpdates.start(readStatus)');
  assert.equal(second.run('panelUpdates.confirmSubmission()'), true);
  assert.deepEqual(calls, ['/api/update', '/api/update?refresh=1', '/api/update']);
  await check(second, {...available, latest_version: '0.4.10', release_url: 'javascript:alert(1)'});
  const next = second.run('panelUpdates.confirmSubmission()');
  assert.equal(second.element('update-release').href, 'https://github.com/oksoko-ai/oksoko/releases');
  second.element('update-continue').onclick();
  second.element('update-continue').onclick();
  assert.equal(await next, true);
});

test('failed, current and invalidated status checks permit work without a prompt', async () => {
  const page = browser();
  page.context.fail = async () => { throw Error('offline'); };
  await page.run('panelUpdates.start(fail)');
  assert.equal(page.run('panelUpdates.confirmSubmission()'), true);
  await check(page, {status: 'current'});
  assert.equal(page.run('panelUpdates.confirmSubmission()'), true);
  let stale;
  page.context.readStale = () => new Promise(resolve => { stale = resolve; });
  const checking = page.run('panelUpdates.start(readStale)');
  page.run('panelUpdates.reset()');
  stale(available);
  await checking;
  assert.equal(page.run('panelUpdates.confirmSubmission()'), true);
});

for (const flow of [
  {name: 'composer', app: 1, draft: 'draft', path: '/api/chats/chat/messages',
    setup: `
      current = {id: 'chat'};
      drawChat = drawHistory = refreshHistory = () => {};
      api = async (path, body) => { writes.push({path, body}); return {chat: current}; };
      sendButton.disabled = false;
    `, submit: 'submitMessage()'},
  {name: 'chat work', app: 1, draft: 'work-draft', path: '/api/chats/chat/work',
    setup: `
      workRequest = {chat: 'chat', sourceDraft: null};
      byId('work-mode').value = 'analysis';
      updateJob = openChat = refreshHistory = () => {};
      api = async (path, body) => { writes.push({path, body}); return {job: {chat_id: 'chat'}}; };
    `, submit: 'sendWork()'},
  {name: 'project work', app: 2, draft: 'prompt', path: '/api/jobs',
    setup: `
      token = 'panel-key';
      projects.value = 'project';
      request = async (path, body) => { writes.push({path, body}); };
    `, submit: "queue.handlers.submit({preventDefault() {}})"},
]) {
  test(flow.name + ' preserves the draft on update and submits once on continue', async () => {
    for (const proceed of [false, true]) {
      const page = browser(flow.app);
      const writes = page.context.writes = [];
      if (flow.app === 1) page.run("session = {key: 'panel-key'}; newRequestId = () => 'request-id';");
      page.run(flow.setup);
      page.element(flow.draft).value = 'Original draft';
      await check(page);
      const submission = page.run(flow.submit);
      await tick();
      assert.equal(page.element('update-dialog').open, true);
      assert.deepEqual(writes, []);
      await page.run(flow.submit);
      if (proceed) {
        page.element('update-continue').onclick();
        page.element('update-continue').onclick();
      } else {
        page.element('update-instructions').onclick();
        page.element('update-back').onclick();
      }
      await submission;
      assert.deepEqual(writes.map(call => call.path), proceed ? [flow.path] : []);
      if (proceed) {
        assert.equal(writes[0].body.text || writes[0].body.prompt, 'Original draft');
      } else {
        assert.equal(page.element(flow.draft).value, 'Original draft');
      }
    }
  });
}
