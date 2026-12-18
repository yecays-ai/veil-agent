const {test} = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

const source = ['chat-inspection.js', 'workspace-memory-editors.js', 'workspace-brain-diagnostics.js', 'workspace-brain.js']
  .map(file => fs.readFileSync(path.join(__dirname, '..', file), 'utf8')).join('\n');

class Element {
  constructor(tag) {
    this.tag = tag;
    this.children = [];
    this.style = {};
    this.dataset = {};
    this.listeners = {};
    this.attributes = {};
    this.className = '';
    this.classList = { contains: () => false, add() {}, remove() {} };
    this.textContent = '';
    this.value = '';
  }
  append(...children) { this.children.push(...children); }
  prepend(...children) { this.children.unshift(...children); }
  replaceChildren(...children) { this.children = children; }
  setAttribute(name, value) { this.attributes[name] = value; }
  addEventListener(name, fn) { this.listeners[name] = fn; }
  scrollIntoView() {}
  querySelectorAll(selector) {
    return this.children.filter(child => child instanceof Element).flatMap(child => [
      ...(child.className.split(' ').includes(selector.slice(1)) ? [child] : []),
      ...child.querySelectorAll(selector),
    ]);
  }
}

const settle = () => new Promise(resolve => setImmediate(resolve));
const savedRow = id => ({memory_id: id, title: id});
const library = (...ids) => ({items: ids.map(savedRow), filtered: ids.length, total: ids.length});
function workspace(confirm = () => false) {
  const view = new Element('section');
  const find = selector => view.querySelectorAll(selector)[0];
  const document = {
    createElement: tag => new Element(tag),
    createElementNS: (_ns, tag) => new Element(tag),
    getElementById: id => id === 'memory-view' ? view : view.children[0],
  };
  const window = {confirm};
  const copied = [];
  const navigator = {clipboard: {writeText: async text => copied.push(text)}};
  vm.runInNewContext(source, {window, document, navigator, URLSearchParams});
  const calls = [];
  const req = (url, options) => new Promise(resolve => calls.push({
    url, options, respond: (data, ok = true) => resolve({ok, status: ok ? 200 : 404, json: async () => data}),
  }));
  window.veilBrain.mountMemoryLibraryAddon(req);
  return {view, find, calls, req, copied, brain: window.veilBrain};
}

for (const order of ['detail first', 'list first']) {
  test('direct archive jump is not overwritten: ' + order, async () => {
    const {view, find, calls, brain} = workspace();
    brain.openMemory('target-31');
    const [list, detail] = calls;
    assert.equal(new URL(detail.url, 'http://local').searchParams.get('id'), 'target-31');
    if (order === 'detail first') {
      detail.respond(library('target-31'));
      await settle();
      list.respond(library('first', 'second', 'third'));
    } else {
      list.respond(library('first', 'second', 'third'));
      await settle();
      detail.respond(library('target-31'));
    }
    await settle();
    assert.equal(find('.reader-title').textContent, 'target-31');
    const cards = view.querySelectorAll('.index-item');
    assert.ok(cards.every(card => card.attributes['aria-current'] === 'false'));
    cards[2].listeners.click();
    assert.equal(find('.reader-title').textContent, 'third');
    assert.equal(cards[2].attributes['aria-current'], 'true');
    assert.equal(calls.length, 2);
  });
}

test('empty filter removes old edit controls and pending explicit reads cannot bring them back', async () => {
  const {view, find, calls, brain} = workspace();
  calls[0].respond(library('first'));
  await settle();
  assert.equal(find('.reader-title').textContent, 'first');
  brain.openMemory('late');
  const filter = find('.filter-bar').children[0];
  filter.value = 'no match';
  filter.listeners.keydown({key: 'Enter'});
  calls[2].respond(library());
  await settle();
  calls[1].respond(library('late'));
  await settle();
  assert.equal(view.querySelectorAll('.reader-title').length, 0);
  assert.equal(find('.reader-pane').children[0].children[1].textContent, '\u65e0\u5339\u914d\u8bb0\u5fc6');
});

test('growth switching blocks stale exports and drops late reports', async () => {
  const {view, calls, req, brain} = workspace();
  const growth = (from, to) => ({summary: {from_date: from, to_date: to}, days: []});
  const render = brain.renderPage('brain-home', view, req);
  const [overview, period] = calls.slice(1);
  overview.respond({counts: {}, layers: [], consolidation: {available: true, policy_version: 'test-policy'}});
  period.respond(growth('2026-11-24', '2026-11-30'));
  await render;
  assert.equal(calls.length, 3);
  const buttons = view.querySelectorAll('.veil-btn');
  const copy = buttons.find(b => b.textContent === '\u590d\u5236\u6458\u8981\u62a5\u544a');
  const preview = buttons.find(b => b.textContent === '\u9884\u89c8\u62a5\u544a');
  const ranges = view.querySelectorAll('.seg-tabs')[0].children;
  copy.listeners.click();
  assert.match(calls[3].url, /from_date=2026-11-24/);
  ranges.find(b => b.dataset.range === '30d').listeners.click();
  assert.equal(copy.disabled, true);
  copy.listeners.click();
  assert.equal(calls.length, 5);
  calls[3].respond({markdown: 'STALE'});
  await settle();
  assert.equal(preview.hidden, true);
  calls[4].respond({}, false);
  await settle();
  assert.equal(copy.disabled, true);
  ranges.find(b => b.dataset.range === 'today').listeners.click();
  calls[5].respond(growth('2026-11-30', '2026-11-30'));
  await settle();
  assert.equal(copy.disabled, false);
  copy.listeners.click();
  assert.match(calls[6].url, /from_date=2026-11-30&to_date=2026-11-30/);
});

test('growth date details and reports keep only the latest user selection', async () => {
  const {view, calls, req, copied, brain} = workspace();
  const render = brain.renderPage('brain-home', view, req);
  calls[1].respond({counts: {}, layers: []});
  calls[2].respond({summary: {from_date: '2026-11-24', to_date: '2026-11-30'},
    days: [{date: '2026-11-29'}, {date: '2026-11-30'}]});
  await render;
  view.querySelectorAll('.growth-col')[0].listeners.click();
  view.querySelectorAll('.growth-col')[1].listeners.click();
  assert.match(calls[3].url, /date=2026-11-29/);
  assert.match(calls[4].url, /date=2026-11-30/);
  calls[4].respond({changes: [{title: 'the second selection'}]});
  await settle();
  calls[3].respond({changes: [{title: 'stale date detail'}]});
  await settle();
  assert.match(view.querySelectorAll('.flat-entry').map(row=>row.children[0].textContent).join(), /the second selection/);
  assert.doesNotMatch(view.querySelectorAll('.flat-entry').map(row=>row.children[0].textContent).join(), /stale date detail/);

  const reports = view.querySelectorAll('.veil-btn');
  const summary = reports.find(button => button.textContent === '复制摘要报告');
  const full = reports.find(button => button.textContent === '复制完整诊断报告');
  summary.listeners.click();
  full.listeners.click();
  assert.match(calls[5].url, /format=summary/);
  assert.match(calls[6].url, /format=full/);
  calls[6].respond({markdown: 'new report to copy'});
  await settle();
  calls[5].respond({markdown: 'stale report to ignore'});
  await settle();
  assert.deepEqual(copied, ['new report to copy']);
});

test('desktop workspace navigation: open A, switch B, leave, re-enter, late A cannot overwrite', async () => {
  const fullSource = [
    'chat-inspection.js',
    'workspace-memory-editors.js',
    'workspace-brain-diagnostics.js',
    'workspace-brain.js',
    'workspace-shell.js',
  ].map(file => fs.readFileSync(path.join(__dirname, '..', file), 'utf8')).join('\n');

  const root = new Element('div');
  const log = new Element('div');
  log.id = 'log';
  log.parentElement = root;
  const memoryView = new Element('section');
  memoryView.id = 'memory-view';
  root.append(log, memoryView);

  const body = new Element('body');
  body.classList = { contains: () => false, add() {}, remove() {} };
  body.dataset = { currentPage: 'chat' };
  const docEl = new Element('html');
  docEl.dataset = {};

  const byId = id => {
    if (id === 'log') return log;
    if (id === 'memory-view') return memoryView;
    const findId = node => {
      if (node.id === id) return node;
      for (const child of node.children || []) {
        if (child instanceof Element) {
          const hit = findId(child);
          if (hit) return hit;
        }
      }
      return null;
    };
    return findId(root);
  };

  const document = {
    body,
    documentElement: docEl,
    createElement: tag => new Element(tag),
    createElementNS: (_ns, tag) => new Element(tag),
    getElementById: byId,
    querySelector: sel => sel === '.workspace' ? root : null,
    querySelectorAll: () => [],
    addEventListener() {},
  };

  const calls = [];
  const req = url => new Promise(resolve => calls.push({
    url, respond: (data, ok = true) => resolve({ok, status: ok ? 200 : 404, json: async () => data}),
  }));

  const window = {
    workspaceRequest: req,
    addEventListener() {},
  };
  const context = {
    window,
    document,
    navigator: {clipboard: {writeText: async () => true}},
    location: {search: ''},
    URLSearchParams,
    requestAnimationFrame: fn => { fn(); return 1; },
    cancelAnimationFrame() {},
    characterName: () => 'Peter',
  };
  vm.runInNewContext(fullSource, context);

  window.veilWorkspace.init({
    request: req,
    setPage: page => {
      body.dataset.currentPage = page;
      window.veilWorkspace.onPage(page);
    },
  });

  // 1. Open memory A from desktop workspace entry (request stays pending)
  await window.veilWorkspace.openMemory('mem-A');
  assert.equal(calls.length, 1);
  assert.equal(new URL(calls[0].url, 'http://local').searchParams.get('id'), 'mem-A');
  const reqA = calls[0];

  // 2. Switch to memory B and let B complete
  await window.veilWorkspace.openMemory('mem-B');
  assert.equal(calls.length, 2);
  assert.equal(new URL(calls[1].url, 'http://local').searchParams.get('id'), 'mem-B');
  calls[1].respond(library('mem-B'));
  await settle();
  assert.equal(memoryView.querySelectorAll('.reader-title')[0].textContent, 'mem-B');

  // 3. Leave memory -> enter brain-home (home requests stay pending)
  await window.veilWorkspace.go('brain-home');
  assert.equal(body.dataset.currentPage, 'brain-home');
  const homeCalls = calls.slice(2);
  assert.equal(homeCalls.length, 2);
  assert.match(homeCalls[0].url, /\/api\/brain\/overview/);
  assert.match(homeCalls[1].url, /\/api\/brain\/growth/);

  // 4. Re-enter memory (must not duplicate addon; reloads fresh list)
  await window.veilWorkspace.go('memory');
  assert.equal(body.dataset.currentPage, 'memory');
  assert.equal(memoryView.children.filter(c => c.id === 'brain-library-addon').length, 1);
  const reenterListReq = calls[calls.length - 1];
  assert.match(reenterListReq.url, /\/api\/memory\/library\?/);
  reenterListReq.respond(library('mem-C', 'mem-B'));
  await settle();
  // mem-B is still in the re-entered list, so selection stays on mem-B (and list highlights it)
  assert.equal(memoryView.querySelectorAll('.reader-title')[0].textContent, 'mem-B');
  const cards = memoryView.querySelectorAll('.index-item');
  assert.equal(cards.find(c => c.dataset.memId === 'mem-B').attributes['aria-current'], 'true');
  assert.equal(cards.find(c => c.dataset.memId === 'mem-C').attributes['aria-current'], 'false');

  // 5. Late response for A arrives LAST, and stale brain-home response arrives late too
  reqA.respond(library('mem-A'));
  homeCalls[0].respond({counts: {active: 99}, layers: []});
  homeCalls[1].respond({summary: {from_date: '2026-12-11', to_date: '2026-12-18'}, days: []});
  await settle();

  // Memory detail MUST remain mem-B (late A completely dropped)
  assert.equal(memoryView.querySelectorAll('.reader-title')[0].textContent, 'mem-B');
  // Brain home host MUST NOT have been rendered by the stale response after leaving brain-home
  const homeHost = byId('brain-home-view').children[1];
  assert.equal(homeHost.querySelectorAll('.kpi-grid').length, 0);
});

const editable = (revision, body) => ({items: [{
  memory_id: 'one', title: 'One', edit_revision: revision, body_exact: body, bucket: 'dynamic',
}], filtered: 1, total: 1});
function descendants(el) {
  return el.children.filter(n => n instanceof Element).flatMap(n => [n, ...descendants(n)]);
}
const editor = view => descendants(view).find(n => n.attributes['aria-label'] === '\u8bb0\u5fc6\u6b63\u6587');
const button = (view, title) => descendants(view).find(n => n.tag === 'button' && n.textContent === title);
const save = view => button(view, '\u4fdd\u5b58\u4fee\u6539');

test('reopened memory drafts retain their revision and pending write status', async () => {
  const {view, calls, req, brain} = workspace();
  calls[0].respond(editable('old', 'Before'));
  await settle();
  editor(view).value = 'Local draft';
  editor(view).listeners.input();
  brain.leavePage('memory');
  brain.mountMemoryLibraryAddon(req);
  calls[1].respond(editable('new', 'Updated in the background'));
  await settle();
  assert.equal(editor(view).value, 'Local draft');
  assert.equal(save(view).disabled, true);
  button(view, '\u5df2\u6838\u5bf9\u65b0\u7248\uff0c\u7ee7\u7eed\u7f16\u8f91\u8349\u7a3f').listeners.click();
  assert.equal(save(view).disabled, false);
  save(view).listeners.click();
  assert.equal(JSON.parse(calls[2].options.body).expected_sha256, 'new');
  brain.leavePage('memory');
  brain.mountMemoryLibraryAddon(req);
  calls[3].respond(editable('new', 'Updated in the background'));
  await settle();
  assert.equal(save(view).disabled, true);
  save(view).listeners.click();
  assert.equal(calls.length, 4);
  calls[2].respond({error: 'Fixture write failed'}, false);
  await settle();
  assert.equal(save(view).disabled, false);
  assert.ok(descendants(view).some(n => n.textContent === 'Fixture write failed'));
});

test('normal navigation restores a cancelled first list without replacing linked detail', async () => {
  const {view, calls, req, brain} = workspace();
  brain.leavePage('memory');
  brain.openMemory('target');
  calls[1].respond(library('target'));
  await settle();
  brain.mountMemoryLibraryAddon(req);
  assert.equal(calls.length, 3);
  calls[0].respond(library('old list'));
  calls[2].respond(library('new list'));
  await settle();
  assert.equal(view.querySelectorAll('.index-item')[0].dataset.memId, 'new list');
  assert.equal(view.querySelectorAll('.reader-title')[0].textContent, 'target');
});


test('an archive of A refreshes the list while keeping open B and cancel delete is inert', async () => {
  const {view, calls} = workspace();
  const active = {items: ['A', 'B'].map(id => ({...editable('r1','Before').items[0], memory_id:id, title:id})), filtered:2};
  calls[0].respond(active);
  await settle();
  const archive = button(view, '移入归档');
  assert.ok(archive);
  archive.listeners.click();
  assert.equal(calls[1].url, '/api/memory/archive');
  view.querySelectorAll('.index-item')[1].listeners.click();
  const oldStatus = descendants(view).map(n => n.textContent).join('|');
  button(view, '删除').listeners.click();
  assert.equal(calls.length, 2);
  assert.equal(descendants(view).map(n => n.textContent).join('|'), oldStatus);
  calls[1].respond({message: 'Archived'});
  await settle();
  assert.match(calls[2].url, /\/api\/memory\/library\?/);
  calls[2].respond(library('B'));
  await settle();
  assert.equal(view.querySelectorAll('.reader-title')[0].textContent, 'B');
  assert.deepEqual(view.querySelectorAll('.index-item').map(n => n.dataset.memId), ['B']);
});

test('acknowledging an update identical to the draft clears the draft instead of saving it again', async () => {
  const {view, calls, req, brain} = workspace();
  calls[0].respond(editable('old', 'Before'));
  await settle();
  editor(view).value = 'Converged';
  editor(view).listeners.input();
  brain.leavePage('memory');
  brain.mountMemoryLibraryAddon(req);
  calls[1].respond(editable('new', 'Converged'));
  await settle();
  button(view, '已核对新版，继续编辑草稿').listeners.click();
  assert.equal(button(view, '丢弃我的草稿，采用服务器版本'), undefined);
  assert.equal(editor(view).value, 'Converged');
});

test('an older A write cannot leave the current B detail stale after both lock', async () => {
  const {view, calls} = workspace();
  const models = locked => ({items: ['A', 'B'].map(id => ({
    ...editable('r1', 'Before').items[0], memory_id: id, title: id, locked,
  })), filtered: 2, total: 2});
  calls[0].respond(models(false));
  await settle();
  button(view, '\u9501\u5b9a\uff08\u4ed6\u4e0d\u80fd\u6539\uff09').listeners.click();
  const writeA = calls[1];
  view.querySelectorAll('.index-item')[1].listeners.click();
  button(view, '\u9501\u5b9a\uff08\u4ed6\u4e0d\u80fd\u6539\uff09').listeners.click();
  const writeB = calls[2];
  writeB.respond({message: 'Locked B'});
  await settle();
  writeA.respond({message: 'Locked A'});
  await settle();
  assert.equal(calls.length, 5);
  calls[4].respond(models(true));
  await settle();
  calls[3].respond(models(false));
  await settle();
  assert.equal(view.querySelectorAll('.reader-title')[0].textContent, 'B');
  button(view, '\u89e3\u9501').listeners.click();
  assert.deepEqual(JSON.parse(calls[5].options.body), {id: 'B', locked: false});
});
