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
function workspace() {
  const view = new Element('section');
  const find = selector => view.querySelectorAll(selector)[0];
  const document = {
    createElement: tag => new Element(tag),
    createElementNS: (_ns, tag) => new Element(tag),
    getElementById: id => id === 'memory-view' ? view : view.children[0],
  };
  const window = {};
  const copied = [];
  const navigator = {clipboard: {writeText: async text => copied.push(text)}};
  vm.runInNewContext(source, {window, document, navigator, URLSearchParams});
  const calls = [];
  const req = url => new Promise(resolve => calls.push({
    url, respond: (data, ok = true) => resolve({ok, status: ok ? 200 : 404, json: async () => data}),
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
