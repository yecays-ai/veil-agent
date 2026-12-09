'use strict';
const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const path = require('node:path');

test('mobile message snapshots can load out of order and change steps independently', async () => {
  const element = () => ({
    children: [],
    append(...children) { this.children.push(...children); },
    appendChild(child) { this.append(child); },
    replaceChildren() { this.children = []; },
    addEventListener() {},
    setAttribute() {},
    showModal() {},
  });
  const pending = new Map();
  const body = element();
  const context = {
    document: {body, documentElement: {classList: {contains: name => name === 'mobile'}}, createElement: element},
    window: {},
  };
  vm.runInNewContext(fs.readFileSync(path.join(__dirname, '../chat-inspection.js'), 'utf8'), context);
  const inspection = context.window.createVeilChatInspection({
    $: element, shortTime: () => '',
    api: url => new Promise(resolve => pending.set(url, resolve)),
  });
  const first = inspection.openSnapshotForMessage('one');
  const second = inspection.openSnapshotForMessage('two');
  function finish(id) {
    const data = {request_id: id, steps: [1, 2].map(n => ({model: id + n, blocks: [{instruction_id: 'config'}]}))};
    pending.get('/api/request-snapshot?message_id=' + id)({ok: true, json: async () => data});
  }
  finish('two');
  assert.equal(await second, true);
  finish('one');
  assert.equal(await first, true);
  const [one, two] = body.children.map(dialog => dialog.children[1]);
  const model = detail => detail.children[0].children[1].textContent;
  assert.match(model(one), /^one2/);
  assert.match(model(two), /^two2/);
  one.children[1].children[0].onclick();
  assert.match(model(one), /^one1/);
  assert.match(model(two), /^two2/);
  assert.equal(one.children[2].children.length, 2, 'no instruction editing in mobile');
});
