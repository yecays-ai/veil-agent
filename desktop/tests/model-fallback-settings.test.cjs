'use strict';
const test = require('node:test');
const assert = require('node:assert/strict');
const { readFileSync } = require('node:fs');
const { resolve } = require('node:path');
const vm = require('node:vm');

function setup(mobile=false) {
  const ids = new Map();
  const node = () => ({
    children: [], value: '', dataset: {},
    get firstChild() { return this.children[0]; },
    append(...items) { this.children.push(...items); },
    replaceChildren(...items) { this.children = items; },
    addEventListener() {},
  });
  const $ = id => { if (!ids.has(id)) ids.set(id, node()); return ids.get(id); };
  const desktopPanel = node();
  const document = { createElement: node, createTextNode: text => text,
    querySelectorAll: selector => selector === '[data-desktop-model-settings]' ? [desktopPanel] : [] };
  const window = mobile ? { veilMobile: {} } : {};
  vm.runInNewContext(readFileSync(resolve(__dirname, '../chat-model-settings.js'), 'utf8'),
    { document, window, characterName: () => "Fixture" });
  return { $, window, desktopPanel };
}

test('model settings save just the ordered backup list and reflect server state', async () => {
  const { $, window } = setup();
  let view = { use: {}, endpoints: [], output_limits: { chat: 1024, tools: 128 },
    models: ['a', 'b', 'no-key'].map(id => ({
      id, model: id, builtin: true, supports_tools: id === 'a' ? false : undefined, key_set: id !== 'no-key',
    })), authorized_models: ['b'] };
  const api = async (path, body) => {
    assert.equal(path, '/api/models');
    assert.deepEqual(JSON.parse(JSON.stringify(body)), { fallback: { id: 'a', enabled: true } });
    view = { ...view, authorized_models: ['b', 'a'] };
    return { ok: true, json: async () => ({ models: view }) };
  };
  window.createVeilModelSettings({ $, api, add() {}, syncVeilSelect() {}, isStopping: () => false })(view);
  const rows = () => $('model-fallback-list').children;
  assert.equal(rows().length, 1);
  assert.equal(rows()[0].children[0].textContent, '1. b');
  window.openVeilModelPicker = (_title, choices, _selected, choose) => {
    assert.deepEqual(Array.from(choices, option => option.value), ['a']);
    return choose('a');
  };
  await $('model-fallback-add').onclick();
  assert.deepEqual(Array.from(rows(), row => row.children[0].textContent), ['1. b','2. a']);
});

test('phone advanced form saves and resets only basic parameters', async () => {
  const { $, window, desktopPanel } = setup(true);
  const sent = [];
  const view = { use: {}, endpoints: [], models: [], output_limits: { chat: 1024, tools: 128 },
    request_options: { autonomy: { temperature: 0.8, top_p: 0.7, max_tokens: 42, reasoning_effort: 'high' } } };
  const api = async (path, body) => {
    assert.equal(path, '/api/models');
    sent.push(JSON.parse(JSON.stringify(body)));
    return { ok: true, json: async () => ({ models: view }) };
  };
  $('model-advanced-purpose').value = 'autonomy';
  window.createVeilModelSettings({ $, api, add() {}, syncVeilSelect() {}, isStopping: () => false })(view);
  assert.equal(desktopPanel.hidden, true);
  $('model-advanced-temperature').value = '0';
  $('model-advanced-top-p').value = '0.7';
  $('model-advanced-max-tokens').value = '42';
  await $('model-advanced-save').onclick();
  await $('model-advanced-reset').onclick();
  assert.deepEqual(sent, [
    { request_parameters: { role: 'autonomy', values: { temperature: 0, top_p: 0.7, max_tokens: 42, reasoning_effort: 'high' } } },
    { request_parameters: { role: 'autonomy', values: {} } },
  ]);
});

test('editing the response ceiling does not replay the catalog or unrelated settings', async () => {
  const { $, window } = setup();
  const view = { use: { peter: 'm125678' }, output_limits: { chat: 1024, tools: 128 },
    endpoints: [{ id: 'e125678', name: 'relay', base_url: 'https://relay.invalid/v1' }],
    models: [{ id: 'm125678', endpoint: 'e125678', model: 'fixture', key_set: true }] };
  const sent = [];
  const api = async (path, body) => {
    sent.push([path, JSON.parse(JSON.stringify(body))]);
    return { ok: true, json: async () => ({ models: view }) };
  };
  window.createVeilModelSettings({ $, api, add() {}, syncVeilSelect() {}, isStopping: () => false })(view);
  $('model-chat-output-limit').value = '4321';
  $('model-output-limits-form').onsubmit({ preventDefault() {} });
  assert.deepEqual(sent, [['/api/models', { output_limits: { chat: 4321 } }]]);
});
