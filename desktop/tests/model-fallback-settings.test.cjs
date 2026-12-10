'use strict';
const test = require('node:test');
const assert = require('node:assert/strict');
const { readFileSync } = require('node:fs');
const { resolve } = require('node:path');
const vm = require('node:vm');

test('model settings save just the ordered backup list and reflect server state', async () => {
  const ids = new Map();
  const node = () => ({
    children: [], value: '',
    get firstChild() { return this.children[0]; },
    append(...items) { this.children.push(...items); },
    replaceChildren(...items) { this.children = items; },
    addEventListener() {},
  });
  const $ = id => { if (!ids.has(id)) ids.set(id, node()); return ids.get(id); };
  const document = { createElement: node, createTextNode: text => text, querySelectorAll: () => [] };
  const window = {};
  vm.runInNewContext(readFileSync(resolve(__dirname, '../chat-model-settings.js'), 'utf8'),
    { document, window, characterName: () => "Fixture" });
  let view = { use: {}, endpoints: [], output_limits: { chat: 1024, tools: 128 },
    models: ['a', 'b', 'no-key'].map(id => ({
      id, model: id, builtin: true, supports_tools: id === 'a' ? null : true, key_set: id !== 'no-key',
    })), authorized_models: ['b'] };
  const api = async (path, body) => {
    assert.equal(path, '/api/models');
    assert.deepEqual(JSON.parse(JSON.stringify(body)), { fallback: { id: 'a', enabled: true } });
    view = { ...view, authorized_models: ['b', 'a'] };
    return { ok: true, json: async () => ({ models: view }) };
  };
  window.createVeilModelSettings({ $, api, add() {}, syncVeilSelect() {}, isStopping: () => false })(view);
  const rows = () => $('model-fallback-list').children;
  assert.equal(rows()[0].children[1], 'a');
  assert.equal(rows()[1].children[0].checked, true);
  assert.equal(rows()[2].children[0].disabled, true);
  rows()[0].children[0].checked = true;
  await rows()[0].children[0].onchange();
  assert.equal(rows()[0].children[1], '2. a');
  assert.equal(rows()[1].children[1], '1. b');
});
