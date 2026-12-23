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
  contains(node) { return this === node || this.children.some(child => child instanceof Element && child.contains(node)); }
  querySelector(selector) { return this.querySelectorAll(selector)[0] || null; }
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
  const window = {confirm, veilDesktop: {copyText: async text => copied.push(text)}};
  const copied = [];
  const navigator = {clipboard: {writeText: async text => copied.push(text)}};
  vm.runInNewContext(source, {window, document, navigator, URLSearchParams});
  const calls = [];
  const req = (url, options) => new Promise(resolve => calls.push({
    url, options, respond: (data, ok = true) => resolve({ok, status: ok ? 200 : 404, data}),
  }));
  window.veilDesktop.request = req;
  window.veilBrain.mountMemoryLibraryAddon();
  return {view, find, calls, req, copied, window, brain: window.veilBrain};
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
  const render = brain.renderPage('brain-home', view);
  const overview = calls[1];
  overview.respond({counts: {}, layers: [], consolidation: {available: true, policy_version: 'test-policy'},
    growth: growth('2026-11-24', '2026-11-30')});
  await render;
  assert.equal(calls.length, 2);
  const buttons = view.querySelectorAll('.veil-btn');
  const copy = buttons.find(b => b.textContent === '\u590d\u5236\u6458\u8981\u62a5\u544a');
  const preview = buttons.find(b => b.textContent === '\u9884\u89c8\u62a5\u544a');
  const ranges = view.querySelectorAll('.seg-tabs')[0].children;
  copy.listeners.click();
  assert.match(calls[2].url, /from_date=2026-11-24/);
  ranges.find(b => b.dataset.range === '30d').listeners.click();
  assert.equal(copy.disabled, true);
  copy.listeners.click();
  assert.equal(calls.length, 4);
  calls[2].respond({markdown: 'STALE'});
  await settle();
  assert.equal(preview.hidden, true);
  calls[3].respond({}, false);
  await settle();
  assert.equal(copy.disabled, true);
  ranges.find(b => b.dataset.range === 'today').listeners.click();
  calls[4].respond(growth('2026-11-30', '2026-11-30'));
  await settle();
  assert.equal(copy.disabled, false);
  copy.listeners.click();
  assert.match(calls[5].url, /from_date=2026-11-30&to_date=2026-11-30/);
});

test('growth date details and reports keep only the latest user selection', async () => {
  const {view, calls, req, copied, brain} = workspace();
  const render = brain.renderPage('brain-home', view);
  calls[1].respond({counts: {}, layers: [], growth: {
    summary: {from_date: '2026-11-24', to_date: '2026-11-30'},
    days: [{date: '2026-11-29'}, {date: '2026-11-30'}]}});
  await render;
  view.querySelectorAll('.growth-col')[0].listeners.click();
  view.querySelectorAll('.growth-col')[1].listeners.click();
  assert.match(calls[2].url, /date=2026-11-29/);
  assert.match(calls[3].url, /date=2026-11-30/);
  calls[3].respond({changes: [{title: 'the second selection'}]});
  await settle();
  calls[2].respond({changes: [{title: 'stale date detail'}]});
  await settle();
  assert.match(view.querySelectorAll('.flat-entry').map(row=>row.children[0].textContent).join(), /the second selection/);
  assert.doesNotMatch(view.querySelectorAll('.flat-entry').map(row=>row.children[0].textContent).join(), /stale date detail/);

  const reports = view.querySelectorAll('.veil-btn');
  const summary = reports.find(button => button.textContent === '复制摘要报告');
  const full = reports.find(button => button.textContent === '复制完整诊断报告');
  summary.listeners.click();
  full.listeners.click();
  assert.match(calls[4].url, /format=summary/);
  assert.match(calls[5].url, /format=full/);
  calls[5].respond({markdown: 'new report to copy'});
  await settle();
  calls[4].respond({markdown: 'stale report to ignore'});
  await settle();
  assert.deepEqual(copied, ['new report to copy']);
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
  brain.mountMemoryLibraryAddon();
  calls[1].respond(editable('new', 'Updated in the background'));
  await settle();
  assert.equal(editor(view).value, 'Local draft');
  assert.equal(save(view).disabled, true);
  button(view, '\u5df2\u6838\u5bf9\u65b0\u7248\uff0c\u7ee7\u7eed\u7f16\u8f91\u8349\u7a3f').listeners.click();
  assert.equal(save(view).disabled, false);
  save(view).listeners.click();
  assert.equal(calls[2].options.expected_sha256, 'new');
  brain.leavePage('memory');
  brain.mountMemoryLibraryAddon();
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
  brain.mountMemoryLibraryAddon();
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
  assert.deepEqual(structuredClone(calls[5].options), {id: 'B', locked: false});
});

test('a report refresh keeps the health settings form while its save is in flight', async () => {
  const {view, calls, req, brain} = workspace();
  const rendered = brain.renderPage('brain-health', view);
  const old = {enabled: true, schedule: 'daily_night'};
  calls[1].respond({settings: old, report: {}});
  await rendered;
  const nodes = node => [node, ...node.children.filter(child => child instanceof Element).flatMap(nodes)];
  const button = name => nodes(view).find(n => n.tag === 'button' && n.textContent === name);
  const radios = nodes(view).filter(n => n.type === 'radio');
  for (const item of radios) item.checked = item.value === 'every_6h';
  const chosen = radios.find(n => n.checked);
  const save = button('保存巡检设置').listeners.click();
  const scan = button('立即全面检查').listeners.click();
  calls[3].respond({settings: old, report: {}});
  await scan;
  calls[2].respond({settings: {enabled: true, schedule: 'every_6h'}});
  await save;
  assert.equal(nodes(view).find(n => n.type === 'radio' && n.checked), chosen);
  assert.equal(chosen.value, 'every_6h');
});


test('a rejected shared clipboard never reports copied', async () => {
  const {view, calls, window, brain} = workspace();
  window.veilDesktop.copyText = async () => { throw new Error('denied'); };
  const rendering = brain.renderPage('brain-home', view);
  calls[1].respond({counts: {}, layers: [], growth: {summary: {from_date:'2026-11-30',to_date:'2026-11-30'}, days: []}});
  await rendering;
  view.querySelectorAll('.veil-btn').find(button => button.textContent === '复制摘要报告').listeners.click();
  calls[2].respond({markdown:'Synthetic report'});
  await settle();
  const text = node => [node.textContent, ...(node.children || []).map(text)].join(' ');
  assert.match(text(view), /已生成（点击预览报告查看）/);
  assert.doesNotMatch(text(view), /已复制/);
});


test('overview refresh keeps the displayed result until the new response arrives', async () => {
  const {view, calls, brain} = workspace();
  const initial = brain.renderPage('brain-home', view);
  calls[1].respond({counts: {active: 9}, layers: []});
  await initial;
  const card = view.querySelectorAll('.kpi-card')[0];
  const refresh = brain.renderPage('brain-home', view);
  assert.ok(view.querySelectorAll('.kpi-card').includes(card));
  assert.match(view.children[0].textContent, /上次结果/);
  assert.equal(card.parentElement?.inert ?? view.children[1].inert, true);
  calls[2].respond({counts: {active: 10}, layers: []});
  await refresh;
  assert.equal(view.querySelectorAll('.kpi-val')[0].textContent, '10');
});
