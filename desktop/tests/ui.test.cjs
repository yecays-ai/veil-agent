'use strict';
const { test } = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs/promises');
const path = require('node:path');

const read = file => fs.readFile(path.join(__dirname, '..', file), 'utf8');
test('pending decisions can be approved directly above the composer', async () => {
  const vm = require('node:vm');
  const node = () => ({
    dataset: {}, children: [], appendChild(x){ this.children.push(x); }, append(...xs){ this.children.push(...xs); },
    replaceChildren(...xs){ this.children = xs; }
  });
  const nodes = Object.fromEntries(['chat-pending-approvals','pending-approvals-block',
    'pending-approvals-list','pending-approvals-count'].map(id => [id,node()]));
  let selected, decision, clickNotification, focused;
  const window = {veilDesktop:{onOpenApprovals(fn){clickNotification=fn;}},
    veilWorkspace:{go(page){selected=page;return true;}}, decidePending(id,state){decision=[id,state];}};
  const document = {getElementById:id=>nodes[id],createElement:node,querySelector:()=>null,querySelectorAll:selector=>selector.includes('chat-pending-approvals') ? nodes['chat-pending-approvals'].children : [],hasFocus:()=>true};
  vm.runInNewContext(await read('approvals-notify.js'),{window,document});
  window.veilApprovalsNotify.render([{id:'printer',status:'pending',kind:'enable',prompt:'开启打印机'}, {id:'budget',status:'pending',kind:'budget',prompt:'追加预算'}]);
  const inline=nodes['chat-pending-approvals'];
  assert.equal(inline.hidden,false);
  const buttons=inline.children[0].children[1].children;
  assert.equal(buttons[0].textContent,'同意开启');
  buttons[0].onclick();
  assert.deepEqual(decision,['printer','approved']);
  assert.equal(selected,undefined);
  await clickNotification();
  assert.equal(selected,'chat');
  for (const card of inline.children) card.querySelector=()=>({focus(){focused=card.dataset.approvalId;}});
  await clickNotification('budget');
  assert.equal(focused,'budget');
  window.veilApprovalsNotify.render([]);
  assert.equal(inline.hidden,true);
});

test('desktop scripts never loop with var, so a click handler cannot capture a stale index', async () => {
  for (const file of ['chat.js', 'peter-page.js', 'fold-settings.js', 'nowhere-activity.js', 'screen-pop.js']) {
    const js = await read(file);
    assert.doesNotMatch(js, /\bfor\s*\(\s*var\b/, `${file} uses for (var …)`);
  }
});

// The other way a button quietly dies: it is bound to an id that the page does not have, which
// throws at bind time and can leave every later binding in the same block unattached.

test('every id the Peter page looks up exists in chat.html', async () => {
  const [html, js] = await Promise.all([read('chat.html'), read('peter-page.js')]);
  const defined = new Set([...html.matchAll(/id="([^"]+)"/g)].map(match => match[1]));
  const referenced = new Set([...js.matchAll(/\$p\('([A-Za-z][\w-]*)'\)/g)].map(match => match[1]));
  assert.deepEqual([...referenced].filter(id => !defined.has(id)), []);
});

// Ticket 413: finished items are not injected, so the page must not count them as 进行中 either,
// and the shared byte budget must be the same number the model sees.

test('the recall summary keeps the relationship base separate from selected recall', async () => {
  const src = await read('chat-inspection.js');
  const extract = name => {
    const match = src.match(new RegExp('function ' + name + '\\(r\\)\\{[\\s\\S]*?\\n\\}'));
    assert.ok(match, name + ' not found');
    return new Function(match[0] + '; return ' + name + ';')();
  };
  const recallText = extract('recallText');
  assert.match(recallText({ relationship_base: { items: ['r1', 'r2'], chars: 20 }, ombre: [], dropped: [] }),
    /关系底色 2 条/);
  assert.match(recallText({ relationship_base: { items: [], reason: 'no_items' }, ombre: [], dropped: [] }),
    /关系底色 0 条（no_items）/);
  const old = recallText({ ombre: [], dropped: [] });
  assert.match(old, /关系底色未记录/);
  assert.doesNotMatch(old, /关系底色 0 条/);
  const details = extract('recallDetails');
  assert.match(details({ relationship_base: { items: ['r1'], chars: 5, tokens: 2 } }),
    /关系底色：存储 \? .*注入 1/);
  assert.match(details({ relationship_base: {
    stored_count: 2, active_count: 1, preselected_items: ['r1'], selected_items: [], items: [],
    dropped: [{ id: 'r1', reason: 'space' }], reason: 'space',
  } }), /存储 2 \/ 有效 1 \/ 初选 1 \/ 选中 0 \/ 注入 0.*space/);
  assert.match(details({}), /关系底色：未记录/);
});

// Diagnostics owns maintenance handoffs. Render ledger text without injecting HTML.

test('catalog sizing preserves manual input and ignores a cancelled endpoint edit', async () => {
  const vm = require('node:vm');
  const script = (await read('chat-model-settings.js')).replace('  return renderModels;', `
    return { setup(view){modelsView=view}, openEndpointForm, openModelForm };
  `);
  const node = ()=>({value:'',dataset:{},children:[],append(x){this.children.push(x)},
    replaceChildren(...items){this.children=items},setAttribute(){},focus(){}});
  const nodes=new Map();
  const $=id=>{if(!nodes.has(id))nodes.set(id,node());return nodes.get(id)};
  const saved=[];
  const endpoint={id:'e1',name:'Relay',base_url:'https://saved.invalid/v1'};
  const ctx={window:{},document:{createElement:node,querySelectorAll:()=>[]}};
  vm.runInNewContext(script,ctx);
  const settings=ctx.window.createVeilModelSettings({$,syncVeilSelect(){},isStopping:()=>false,add(){},
    api:async(path,body)=>{
      if(path==='/api/models/fetch'){
        const models=body.base_url?[{id:'unknown',max_output_tokens:1}]:
          [{id:'unknown'},{id:'sized',max_input_tokens:480000,max_output_tokens:25000}];
        return {ok:true,json:async()=>({ok:true,models})};
      }
      saved.push(JSON.parse(JSON.stringify(body)));
      return {ok:false,json:async()=>({})};
    }});
  settings.setup({endpoints:[endpoint],models:[],use:{},output_limit_overrides:{}});
  settings.openEndpointForm(endpoint);
  $('endpoint-url').value='https://unsaved.invalid/v1';
  await $('endpoint-fetch').onclick();
  $('endpoint-cancel').onclick();
  settings.openModelForm(null);
  $('model-name').value='unknown';
  $('model-max-input').value='120000';
  await $('model-form').onsubmit({preventDefault(){}});
  assert.equal(saved.at(-1).models[0].max_input_tokens,120000);
  assert.equal(saved.at(-1).models[0].provider_output_tokens,undefined);
  await $('model-fetch-btn').onclick();
  $('model-fetch-list').children[0].onclick();
  assert.equal($('model-max-input').value,'120000');
  $('model-fetch-list').children[1].onclick();
  $('model-max-input').value='';
  await $('model-form').onsubmit({preventDefault(){}});
  assert.equal(saved.at(-1).models[0].max_input_tokens,480000);
  assert.equal(saved.at(-1).models[0].provider_output_tokens,25000);
});

test('two different requests with the same error text both stay visible, and a repeated event renders once', async () => {
  const vm = require('node:vm');
  const script = await read('chat.js');
  const start = script.indexOf('function add(kind,text,id,time');
  const end = script.indexOf('function traceBlock(', start);
  assert.ok(start > 0 && end > start, 'add() slice');
  const makeNode = () => ({ children: [], className: '', dataset: {}, textContent: '',
    appendChild() {}, append() {}, prepend() {}, querySelector() { return null; }, replaceChildren() {} });
  const col = { children: [], insertBefore(child) { this.children.push(child); child.parentNode = this; child.nextSibling = null; } };
  const ctx = { col, typing: null, pendingTextBubbles: new Map(), displayedErrorRequests: new Set(), displayedEventIds: new Set(),
    document: { createElement: () => makeNode() }, timelineEnd: () => null, syncMessageReceipt() {},
    selectedMessageIds: new Set(), render: value => value, updateFavoriteBadge() {}, queueBubbleTranslation() {},
    stickerBubble: () => false, previousMessage: null, window: {} };
  vm.createContext(ctx);
  vm.runInContext(script.slice(start, end), ctx);
  assert.ok(ctx.add('error', '同样的错误', 11, null, null, null, 'request-a'));
  assert.ok(ctx.add('error', '同样的错误', 12, null, null, null, 'request-b'),
    'different requests with the same text must both render');
  assert.equal(ctx.add('error', '同样的错误', 12, null, null, null, 'request-b'), undefined,
    'the same event/request must render once');
  assert.equal(ctx.add('error', '同样的错误', 11, null, null, null, 'request-a'), undefined,
    'a repeated delivery of the same request must render once');
});

test('pending approvals read failure is shown instead of looking like there are no requests', async () => {
  const vm = require('node:vm');
  const nodes = {};
  const makeNode = id => (nodes[id] = { id, hidden: false, children: [], textContent: '',
    appendChild(x) { this.children.push(x); }, append() {}, replaceChildren(...xs) { this.children = xs; },
    setAttribute() {}, querySelector() { return null; } });
  for (const id of ['pending-approvals-block', 'pending-approvals-list', 'pending-approvals-count',
    'chat-pending-approvals']) makeNode(id);
  const window = { veilDesktop: { onOpenApprovals() {} } };
  const document = { getElementById: id => nodes[id], hasFocus: () => true,
    createElement: () => ({ children: [], className: '', appendChild(x) { this.children.push(x); }, append() {} }) };
  vm.runInNewContext(await read('approvals-notify.js'), { window, document });
  window.veilApprovalsNotify.render([], true);
  assert.equal(nodes['pending-approvals-block'].hidden, false);
  assert.match(nodes['pending-approvals-count'].textContent, /没读到/);
  window.veilApprovalsNotify.render([], false);
  assert.equal(nodes['pending-approvals-block'].hidden, true);
});

test('windows app refresh preserves old state and discards a stale failure', async () => {
  const vm = require('node:vm');
  const script = await read('chat.js');
  const start = script.indexOf('let windowsAppsSeq=');
  const end = script.indexOf('const inspection=',start);
  const nodes = {};
  const makeNode = () => ({ children: [], textContent: '',
    before(node) { nodes[node.id] = node; }, remove() { delete nodes[this.id]; },
    append(...xs) { this.children.push(...xs); } });
  nodes['windows-apps-list'] = makeNode();
  nodes['windows-apps-candidates'] = makeNode();
  nodes['windows-apps-list'].textContent = 'previous list';
  const pending = [];
  const ctx = { $: id => nodes[id], document: { createElement: makeNode },
    api: () => new Promise(resolve => pending.push(resolve)) };
  vm.createContext(ctx);
  vm.runInContext(script.slice(start, end), ctx);
  const fail = { ok: false, status: 503 };
  const ok = { ok: true, json: async () => ({ apps: [] }) };
  let readResult = ctx.loadWindowsApps();
  pending.shift()(fail);
  await readResult;
  assert.equal(nodes['windows-apps-list'].textContent, 'previous list');
  assert.equal(nodes['windows-apps-error'].children[0].textContent, '重试');
  const stale = ctx.loadWindowsApps();
  const latest = ctx.loadWindowsApps();
  const [oldReply, newReply] = pending.splice(0);
  newReply(ok);
  await latest;
  oldReply(fail);
  await stale;
  assert.equal(nodes['windows-apps-error'], undefined);
});

test('a saved voice deleted on restart gets a re-record prompt instead of a false retry', async () => {
  const vm = require('node:vm');
  const js = await read('chat.js');
  const button = {remove() {this.removed = true;}};
  const nodes = {
    '.voice-status': {textContent:'', classList:{toggle() {}}},
    '.voice-retry': button,
    '.voice-transcript': {},
  };
  const wrap = {querySelector: key => nodes[key] || null, closest: () => msg};
  const msg = {querySelector: () => wrap};
  const media = {id:'fictional-voice', transcription_error:'try again'};
  const ctx = {unsentVoiceBlobs: new Map(), api: async () => ({status: 404, ok: false, json: async () => ({error:'invalid voice'})})};
  vm.createContext(ctx);
  vm.runInContext(await read('chat-voice.js'), ctx);
  await ctx.retryVoice(media, button, wrap);
  assert.equal(nodes['.voice-status'].textContent, '录音已不存在，请重新录制');
  assert.equal(button.removed, true);
});

test('a confirmed timeline receipt wins over a late photo HTTP failure', async () => {
  const vm = require('node:vm');
  const script = await read('chat-photos.js');
  const confirmed = new Set();
  const requests = [];
  let response;
  const ctx = {
    uploadImage: async () => ({id:'uploaded-photo'}),
    findMessageBubble: id => confirmed.has(id) ? {dataset:{messageId:id}} : null,
    api: async (_path, body) => { requests.push(body); return response; },
  };
  vm.runInNewContext(script.slice(script.indexOf('async function sendOneImage('), script.indexOf('function clearSentPhotoDraft(')), ctx);
  const pending = {photoRequestId:'pending-photo',media:{id:'uploaded-photo'}};
  response = {ok:false,status:503,json:async () => ({error:'storage'})};
  await assert.rejects(ctx.sendOneImage(pending,'first caption'), /storage/);
  response = {ok:true,json:async () => ({})};
  await ctx.sendOneImage(pending,'edited retry');
  assert.equal(requests[1].request_id, requests[0].request_id);
  assert.equal(requests[1].text, 'edited retry');
  const delivered = {photoRequestId:'received-photo',media:{id:'uploaded-photo'}};
  let release;
  const body = new Promise(resolve => { release = resolve; });
  response = {ok:false,status:503,json:() => body};
  const send = ctx.sendOneImage(delivered,'keep this caption');
  await Promise.resolve();
  await Promise.resolve();
  confirmed.add('received-photo');
  release({error:'storage'});
  await send;
  assert.equal(requests.at(-1).text, 'keep this caption');
});


test('an accepted photo with a lost send reply reconciles the durable receipt without resubmitting', async () => {
  const vm = require('node:vm');
  const script = await read('chat-photos.js');
  const calls = [];
  let receipt = 'received';
  const ctx = {
    uploadImage: async () => ({id:'uploaded-photo'}),
    findMessageBubble: () => null,
    api: async (url, body) => {
      calls.push([url, body]);
      return url.startsWith('/api/events?') ?
        {ok:true,json:async()=>({photo_receipt:receipt})} :
        {ok:false,status:504,json:async()=>({error:'timeout'})};
    },
  };
  vm.runInNewContext(script.slice(script.indexOf('async function sendOneImage('), script.indexOf('function clearSentPhotoDraft(')), ctx);
  const image = {photoRequestId:'local-photo'};
  await assert.rejects(ctx.sendOneImage(image, 'One caption'), {uncertain:true});
  receipt = 'failed';
  await assert.rejects(ctx.sendOneImage(image, 'One caption'), {uncertain:false});
  receipt = 'processing';
  await assert.rejects(ctx.sendOneImage(image, 'Do not change an uncertain request'), {uncertain:true});
  receipt = 'committed';
  await ctx.sendOneImage(image, 'Still the original caption');
  assert.deepEqual(calls.map(([url])=>url), Array(4).fill(['/api/send', '/api/events?photo_receipt=local-photo']).flat());
  assert.equal(calls[0][1].request_id, 'local-photo');
  assert.equal(calls[0][1].text, 'One caption');
});

test('a terminal photo refusal removes the transient bubble without clearing a newer identical draft', async () => {
  const vm = require('node:vm');
  const script = await read('chat-photos.js');
  const box = {value:'same'};
  const quote = {text:'original'};
  let clearCount = 0;
  const context = {
    box, pendingQuote:quote, photoDraftRevision:2, draftActive:true,
    resizeBox() {}, syncComposing() {}, renderImagePreviews() {},
    clearQuote: () => { clearCount++; },
    window: {},
  };
  vm.runInNewContext(script.slice(script.indexOf('function clearSentPhotoDraft('),
    script.indexOf('async function sendPhotoGroup(')), context);
  const image = {photoRequestId:'old',
    discardDraft:() => context.clearSentPhotoDraft('same', quote, true, 1)};
  let removed = 0, removedImage;
  let bubble = {photoDraft:image, remove(){removed++}};
  context.takePendingText = id => { assert.equal(id, 'old'); const node=bubble; bubble=null; return node; };
  context.detachPhotoBubble = () => {};
  context.syncMessageReceipt = () => {};
  context.removeImage = item => { removedImage=item; };
  context.dropUncommittedPhoto('old');
  context.dropUncommittedPhoto('old');
  assert.equal(removed,1);
  assert.equal(removedImage,image);
  assert.equal(image.uncommitted,true);
  assert.equal(box.value, 'same');
  assert.equal(clearCount, 0);
  context.clearSentPhotoDraft('same', quote, true, 2);
  assert.equal(box.value, '');
  assert.equal(clearCount, 1);
});

test('an acknowledged text with a late HTTP error does not restore the draft or reuse its ID', async () => {
  const vm = require('node:vm');
  const script = await read('chat.js');
  const box = {value:'same text'};
  const sends = [];
  const errors = [];
  const pendingTextBubbles = new Map();
  const confirmed = new Map();
  let next = 0;
  let acknowledge = true;
  const ctx = {
    box, selectedImages: [], sending:false, stopReplyInFlight:false, stopping:false, stopped:false,
    choosingImage:false, voiceSending:false, busy:false, pendingQuote:null, draftRequests:new Map(),
    pendingTextBubbles, window:{},
    newMessageId: () => 'send-'+ ++next,
    rememberBubbleOrigin(){}, setBusy(){}, flushRevealQueue(){}, resizeBox(){}, syncComposing(){}, draftActive:false,
    clearQuote(){}, syncMessageReceipt(){}, scrollIfFollowing: fn => fn(),
    renderBubbleWithMotion: (_event, fn) => fn(),
    findMessageBubble: id => confirmed.get(id),
    takePendingText(id){const node=pendingTextBubbles.get(id); pendingTextBubbles.delete(id); return node;},
    add(kind){if(kind==='error')errors.push(kind);return {remove(){}};},
    async api(_path, {request_id}){
      sends.push(request_id);
      if(acknowledge){
        const node = ctx.takePendingText(request_id);
        node.dataset = {messageId:request_id};
        confirmed.set(request_id,node);
      }
      return {ok:false,status:503,json:async () => ({error:'storage'})};
    },
  };
  vm.runInNewContext(script.slice(script.indexOf('async function send(text)'), script.indexOf("$('new-chat').onclick=")), ctx);
  await ctx.send();
  assert.equal(box.value,'');
  assert.deepEqual(errors,[]);
  box.value = 'same text';
  acknowledge = false;
  await ctx.send();
  assert.notEqual(sends[1], sends[0]);
  assert.equal(box.value,'same text');
  assert.equal(errors.length,1);
  acknowledge = true;
  await ctx.send();
  assert.equal(sends[2], sends[1], 'reuse id only when retrying an unconfirmed delivery');
  assert.equal(box.value,'');
});

test('late voice failure must not overwrite the confirmed message with a retry state', async () => {
  const vm = require('node:vm');
  const ctx = {
    api: async () => {throw new Error('offline');},
    findMessageBubble: id => id === 'voice-send-confirmed' ? {} : null,
  };
  vm.runInNewContext(await read('chat-voice.js'), ctx);
  const confirmed = {id:'confirmed', delivery_error:'stale'};
  await ctx.sendVoice(confirmed);
  assert.equal(confirmed.delivery_error, '');
  await assert.rejects(ctx.sendVoice({id:'not-yet'}), /offline/);
});

test('hidden main windows keep the event cursor alive without polling pending approvals', async () => {
  const vm = require('node:vm');
  const script = await read('chat.js');
  const source = script.slice(script.indexOf('let polling=false'), script.indexOf('imageButton.onclick='));
  const fetched = [], count = {approvals: 0, cursor: 0};
  const node = {style: {}};
  const ctx = {
    document: {hidden: true, body: {dataset: {currentPage: 'chat'}}, addEventListener() {}},
    window: {}, detachedView: null, canLoadChatMedia: true, after: 0, serverStartedAt: null,
    stopping: false, stopped: false, pollFailures: 0, transcribingVoice: false, backgroundCount: 0,
    pendingApproval: null, log: {scrollHeight: 0, scrollTop: 0, clientHeight: 0},
    $: () => node, approvalList: {load() { count.approvals++; }},
    api: async path => { fetched.push(path); return {
      ok: true, json: async () => ({started_at: 'fixture', pending: null, events: [{id: fetched.length}]}),
    }; },
    syncDesktopRail() {}, finishApproval() {}, syncComposing() {}, renderDashboard() {}, setBusy() {},
    receiveEvent(e) { count.cursor = e.id; }, clearTimeout() {}, setTimeout() {}, console,
  };
  vm.createContext(ctx);
  vm.runInContext(source, ctx);
  await ctx.poll();
  assert.equal(count.approvals, 0);
  assert.equal(count.cursor, 1);
  assert.equal(fetched[0], '/api/events?after=0&compact=1');
  ctx.document.hidden = false;
  await ctx.poll();
  assert.equal(count.approvals, 1);
  assert.equal(count.cursor, 2);
  assert.match(fetched[1], /^\/api\/events\?after=1/);
});
