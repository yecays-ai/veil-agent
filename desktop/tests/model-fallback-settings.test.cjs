'use strict';
const test = require('node:test');
const assert = require('node:assert/strict');
const { readFileSync } = require('node:fs');
const { resolve } = require('node:path');
const vm = require('node:vm');

function setup(mobile=false) {
  const ids = new Map();
  const node = () => ({
    children: [], options: [], value: '', dataset: {},
    get firstChild() { return this.children[0]; },
    append(...items) { this.children.push(...items); },
    replaceChildren(...items) { this.children = items; },
    addEventListener() {}, setAttribute() {},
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

test('phone advanced form saves and resets parameters without hiding full model management', async () => {
  const { $, window, desktopPanel } = setup(true);
  const sent = [];
  const view = { use: {}, endpoints: [], models: [],
    request_options: { autonomy: { temperature: 0.8, top_p: 0.7, max_tokens: 42, reasoning_effort: 'high' } } };
  const api = async (path, body) => {
    assert.equal(path, '/api/models');
    sent.push(JSON.parse(JSON.stringify(body)));
    return { ok: true, json: async () => ({ models: view }) };
  };
  $('model-advanced-purpose').value = 'autonomy';
  window.createVeilModelSettings({ $, api, add() {}, syncVeilSelect() {}, isStopping: () => false })(view);
  assert.notEqual(desktopPanel.hidden, true);
  $('model-advanced-temperature').value = '0';
  $('model-advanced-top-p').value = '0.7';
  $('model-advanced-max-tokens').value = '42';
  await $('model-advanced-save').onclick();
  await $('model-advanced-reset').onclick();
  assert.deepEqual(sent, [
    { request_options: { autonomy: { temperature: 0, top_p: 0.7, max_tokens: 42, reasoning_effort: 'high' } } },
    { request_options: {} },
  ]);
});

test('provider cards group models by endpoint and preset chips apply or delete presets', async () => {
  const { $, window } = setup(true);
  const view = { use: { peter: 'm125678' },
    endpoints: [{ id: 'e125678', name: 'relay', base_url: 'https://relay.invalid/v1', key_set: true }],
    models: [{ id: 'm125678', endpoint: 'e125678', model: 'fixture', key_set: true }],
    presets: { '发散': { temperature: 1.1 } } };
  const sent = [];
  const api = async (path, body) => {
    sent.push([path, JSON.parse(JSON.stringify(body))]);
    return { ok: true, json: async () => ({ models: view }) };
  };
  $('model-advanced-purpose').value = 'peter';
  window.createVeilModelSettings({ $, api, add() {}, syncVeilSelect() {}, isStopping: () => false })(view);
  assert.equal($('endpoint-list').children.length, 1);
  assert.equal($('model-preset-chips').children.length, 1);
  await $('model-preset-chips').children[0].children[0].onclick();
  await $('model-preset-chips').children[0].children[1].onclick();
  assert.deepEqual(sent, [
    ['/api/models', { request_options: { peter: { temperature: 1.1 } } }],
    ['/api/models', { presets: {} }],
  ]);
});

test('switching chat model or following chat refreshes the selected model and its profile', async () => {
  const { $, window } = setup(true);
  const sent = [], notices = [];
  let view = { use: {peter:'a',autonomy:'b'}, endpoints: [], output_limits: {chat:1024, tools:128},
    models: ['a','b'].map(id => ({id, model:id, builtin:true, key_set:true})),
    request_options: {peter:{reasoning_effort:'high'}} };
  const api = async (path, body) => {
    assert.equal(path, '/api/models/use');
    sent.push([body.role, body.model]);
    const use = {...view.use, [body.role]:body.model};
    view = {...view, use, request_options: use.peter==='a' ? {peter:{reasoning_effort:'high'}} : {}};
    return {ok:true,json:async()=>({models:view})};
  };
  $('model-advanced-purpose').value = 'peter';
  window.createVeilModelSettings({ $, api, add:(...x)=>notices.push(x), syncVeilSelect() {}, isStopping:()=>false })(view);
  assert.equal($('model-advanced-reasoning').value,'high');
  await $('chat-model-chips').children.find(b=>b.textContent==='b').onclick();
  assert.equal($('model-advanced-reasoning').value,'');
  await $('chat-model-chips').children.find(b=>b.textContent==='a').onclick();
  assert.equal($('model-advanced-reasoning').value,'high');
  $('model-advanced-purpose').value = 'autonomy';
  await $('use-autonomy').onchange({target:{value:'follow-chat'}});
  assert.equal($('model-advanced-selected').textContent,'当前模型：a');
  assert.deepEqual(sent,[['peter','b'],['peter','a'],['autonomy','follow-chat']]);
  assert.ok(notices.every(([kind])=>kind==='notice'));
});

test('a conflict replaces the stale catalog before the next edit or switch', async () => {
  const { $, window } = setup(true);
  const sent = [];
  const old = { use: {peter:'a',autonomy:'b'}, endpoints: [],
    models: ['a','b','c'].map(id => ({id,model:id,builtin:true,key_set:true})) };
  const fresh = {...old, use: {...old.use,peter:'b'}};
  const api = async (path, body) => {
    sent.push([path,body.model]);
    if (sent.length < 3) return {ok:false,json:async()=>({message:'conflict',
      models:sent.length===1?fresh:{...fresh,use:{...fresh.use,peter:'c'}}})};
    return {ok:true,json:async()=>({models:old})};
  };
  window.createVeilModelSettings({$,api,add(){},syncVeilSelect(){},isStopping:()=>false})(old);
  await $('use-peter').onchange({target:{value:'c'}});
  assert.equal($('use-peter').value,'b');
  await $('model-advanced-reset').onclick();
  assert.equal($('use-peter').value,'c');
  await $('use-peter').onchange({target:{value:'a'}});
  assert.deepEqual(sent,[['/api/models/use','c'],['/api/models',undefined],['/api/models/use','a']]);
});

test('chat strength updates existing options and hides for native Gemini', async () => {
  const { $, window } = setup();
  let view={use:{peter:'a'},endpoints:[],models:[{id:'a',builtin:true,model:'fixture',key_set:true,thinking:true}],request_options:{peter:{temperature:.7,extra_body:{custom:true}}}};
  const api=async(path,body)=>{
    assert.equal(path,'/api/models');
    assert.deepEqual(JSON.parse(JSON.stringify(body.request_parameters)),{role:'peter',values:{temperature:.7,reasoning_effort:'high'}});
    view={...view,request_options:{peter:{...view.request_options.peter,...body.request_parameters.values}}};return {ok:true,json:async()=>({models:view})};
  };
  const render=window.createVeilModelSettings({$,api,add(){},syncVeilSelect(){},isStopping:()=>false});
  render(view);assert.equal($('chat-reasoning-quick').hidden,false);
  $('chat-reasoning-level').value='high';await $('chat-reasoning-level').onchange();
  view={...view,models:[{...view.models[0],protocol:'gemini_native'}]};render(view);
  assert.equal($('chat-reasoning-quick').hidden,true);
});

test('header provider only filters; chip switches directly, failure leaves active route', async () => {
  const { $, window } = setup();
  let view={use:{peter:'a'},endpoints:[{id:'one',name:'One'},{id:'two',name:'Two'}],
    models:['a','b','c','d'].map((id,i)=>({id,model:id,key_set:true,endpoint:i<2?'one':'two',endpoint_name:i<2?'One':'Two'}))};
  const sent=[];
  const api=async(path,body)=>{
    assert.equal(path,'/api/models/use');sent.push(body.model);
    if(body.model==='d')throw Error('fixture failure');
    view={...view,use:{peter:body.model}};return {ok:true,json:async()=>({models:view})};
  };
  const render=window.createVeilModelSettings({$,api,add(){},syncVeilSelect(){},isStopping:()=>false});
  const buttons=()=>$('chat-model-chips').children;
  render(view);assert.deepEqual(buttons().map(b=>b.textContent),['a','b']);
  $('chat-provider-select').value='two';$('chat-provider-select').onchange();
  assert.deepEqual(sent,[]);assert.deepEqual(buttons().map(b=>b.textContent),['c','d']);
  await buttons()[0].onclick();assert.equal(view.use.peter,'c');
  await buttons()[1].onclick();assert.equal(view.use.peter,'c');
  assert.equal($('use-peter').value,'c');assert.deepEqual(sent,['c','d']);
});
