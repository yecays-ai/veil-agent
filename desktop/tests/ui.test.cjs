'use strict';
const { test } = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs/promises');
const path = require('node:path');

const read = file => fs.readFile(path.join(__dirname, '..', file), 'utf8');
test('composer approvals support decisions, notification navigation and visible read failures', async () => {
  const vm = require('node:vm');
  const node = () => ({
    dataset: {}, children: [], setAttribute(){}, appendChild(x){ this.children.push(x); }, append(...xs){ this.children.push(...xs); },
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
  window.veilApprovalsNotify.render([], true);
  assert.equal(nodes['pending-approvals-block'].hidden, false);
  assert.match(nodes['pending-approvals-count'].textContent, /没读到/);
  window.veilApprovalsNotify.render([]);
  assert.equal(inline.hidden,true);
  assert.equal(nodes['pending-approvals-block'].hidden, true);
});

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
  const start = script.indexOf('function add(kind,text,');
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
  vm.runInContext(script.slice(script.indexOf('function showEvent('), script.indexOf('function pendingCard(')) +
    script.slice(start, end), ctx);
  let removed = 0;
  const failedPhoto = {dataset:{}, remove() {removed++}};
  ctx.pendingTextBubbles.set('request-a', failedPhoto);
  ctx.pendingTextBubbles.set('unrelated-photo', failedPhoto);
  ctx.takePendingText = id => {const node = ctx.pendingTextBubbles.get(id); ctx.pendingTextBubbles.delete(id); return node};
  ctx.refreshPhotoStack = () => {};
  ctx.removeMessageBubble = () => {};
  ctx.refreshMessageQuotes = () => {};
  ctx.showEvent({kind:'message_removed',message_id:'request-a'});
  assert.equal(removed, 1, 'the failed send clears only its photo preview without adding a bubble');
  assert.equal(col.children.length, 0);
  assert.ok(ctx.add('error', '同样的错误', {id:11,request_id:'request-a'}));
  assert.equal(ctx.pendingTextBubbles.has('unrelated-photo'), true);
  assert.ok(ctx.add('error', '同样的错误', {id:12,request_id:'request-b'}),
    'different requests with the same text must both render');
  assert.equal(ctx.add('error', '同样的错误', {id:12,request_id:'request-b'}), undefined,
    'the same event/request must render once');
  assert.equal(ctx.add('error', '同样的错误', {id:11,request_id:'request-a'}), undefined,
    'a repeated delivery of the same request must render once');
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

test('voice receipt updates preserve transcript and pending/error media state', async () => {
  const vm = require('node:vm');
  const parts = {
    '.voice-clock': {textContent:'',dataset:{}},
    audio: {duration:0,paused:true,ended:false,currentTime:0},
    '.voice-transcript': {textContent:'',hidden:true},
    '.voice-status': {textContent:'',classList:{toggle(){}}},
    '.voice-actions': {replaceChildren(){},append(){}},
  };
  const wrap = {voiceMedia:{},querySelector:key=>parts[key]};
  const ctx = {characterName:()=> 'Peter', veilElement:(_tag,_class,text)=>({textContent:text,setAttribute(){}})};
  vm.runInNewContext(await read('chat-voice.js'),ctx);
  ctx.updateVoiceMessage(wrap,{transcript:'we went to the bakery',transcription_pending:true});
  ctx.updateVoiceMessage(wrap,{character_listen_count:1});
  assert.equal(parts['.voice-transcript'].textContent,'we went to the bakery');
  ctx.updateVoiceMessage(wrap,{transcription_pending:false});
  assert.match(parts['.voice-status'].textContent,/Peter heard this/);
  ctx.updateVoiceMessage(wrap,{transcription_error:'failed'});
  ctx.updateVoiceMessage(wrap,{character_listen_count:2});
  assert.equal(parts['.voice-transcript'].textContent,'we went to the bakery');
  assert.match(parts['.voice-status'].textContent,/failed/);
  assert.equal(wrap.voiceMedia.character_listen_count,2);
  ctx.updateVoiceMessage(wrap,{id:'media-1',transcript:'recovered',transcription_pending:false});
  assert.equal(parts['.voice-transcript'].textContent,'recovered');
  assert.match(parts['.voice-status'].textContent,/Peter heard this 2 times/);
});

test('a deleted voice has no retry, and manual transcription never resends canonical audio', async () => {
  const vm = require('node:vm');
  const node = () => ({dataset:{},children:[],classList:{toggle() {}},setAttribute(){},
    replaceChildren(){this.children=[]},append(button){this.children.push(button)},querySelectorAll(){return this.children}});
  const parts = Object.fromEntries(['clock','status','actions','transcript'].map(id=>['.voice-'+id,node()]));
  const sent=[], msg={dataset:{messageId:'canonical'}};
  const wrap={querySelector:key=>parts[key],closest:()=>msg};
  const ctx={veilElement:(_tag,_class,text)=>({...node(),textContent:text}),api:async path=>{
    sent.push(path);return {status:404,ok:false,json:async()=>({})};
  }};
  vm.runInNewContext(await read('chat-voice.js'),ctx);
  await ctx.retryVoice({id:'fixture',transcription_error:'failed'},wrap);
  assert.equal(parts['.voice-status'].textContent,'录音已不存在');
  assert.deepEqual(parts['.voice-actions'].children.map(button=>button.textContent),['删除']);
  assert.deepEqual(sent,['/api/voice/retry']);
  ctx.api=async path=>{sent.push(path);return {ok:true,json:async()=>({transcript:'native recording'})}};
  await ctx.retryVoice({id:'native'},wrap,true);
  assert.equal(parts['.voice-transcript'].textContent,'native recording');
  assert.deepEqual(sent,['/api/voice/retry','/api/voice/retry']);
});

test('message edits keep the draft on rejection and close only on save', async () => {
  const vm = require('node:vm');
  const script = await read('chat-bubbles.js');
  let dialog, finish, closed = 0;
  const ctx = {
    veilElement: () => ({setAttribute(){},setSelectionRange(){},focus(){}}),
    openChatDialog: options => {dialog=options;return ()=>closed++},
    runMessageAction: () => new Promise(resolve=>{finish=resolve}),
  };
  vm.runInNewContext(script.slice(script.indexOf('function showMessageEditDialog('),
    script.indexOf('function showMessageActions(')),ctx);
  ctx.showMessageEditDialog({dataset:{messageId:'existing',messageText:'before'}});
  const [input,status]=dialog.content, save=dialog.buttons[1];
  input.value='after';
  const first=save.onclick();
  assert.equal(closed,0);
  assert.equal(input.readOnly,true);
  finish('Peter 正忙');
  await first;
  assert.equal(closed,0);
  assert.equal(input.value,'after');
  assert.equal(status.textContent,'Peter 正忙');
  const retry=save.onclick();
  finish(undefined);
  await retry;
  assert.equal(closed,1);
});

test('an edit of a visible bubble bypasses pending reply animation', async () => {
  const vm = require('node:vm');
  const script = await read('chat.js');
  const shown=[], revealQueue=[{kind:'assistant'}];
  const ctx = {
    showEvent: event=>shown.push(event), findMessageBubble: id=>id==='visible',
    displayedEventIds:new Set(),displayedErrorRequests:new Set(),revealQueue,
    prefetchLiveBubble(){},revealNext(){},
  };
  vm.runInNewContext(script.slice(script.indexOf('function receiveEvent('),script.indexOf('function add(')),ctx);
  const edited={kind:'message_updated',message_id:'visible',edited:true,text:'saved'};
  ctx.receiveEvent(edited,false);
  assert.deepEqual(shown,[edited]);
  assert.equal(revealQueue.length,1);
  ctx.receiveEvent({...edited,message_id:'not-yet-visible'},false);
  assert.equal(revealQueue.length,2);
});

test('clearing a sent photo caption preserves a newer identical draft', async () => {
  const vm = require('node:vm');
  const script = await read('chat-photos.js');
  const box = {value:'same'}, quote = {text:'original'};
  let cleared = 0;
  const context = {
    box, pendingQuote:quote, photoDraftRevision:2, chatComposer:{forgetDraft(){}},
    resizeBox() {}, syncComposing() {}, clearQuote: () => { cleared++; }, window: {},
  };
  vm.runInNewContext(script.slice(script.indexOf('function clearSentPhotoDraft('),
    script.indexOf('async function sendPhotoGroup(')), context);
  context.clearSentPhotoDraft('same',quote,true,1);
  assert.equal(box.value,'same');
  assert.equal(cleared,0);
  context.clearSentPhotoDraft('same',quote,true,2);
  assert.equal(box.value,'');
  assert.equal(cleared,1);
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
    choosingImage:false, voiceRecorder:null, voicePermissionPending:false, voiceSending:false, busy:false, pendingQuote:null, draftRequests:new Map(),
    pendingTextBubbles, window:{}, chatComposer:{forgetDraft(){}},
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
  const start = script.indexOf('async function send('), end = script.indexOf("$('new-chat').onclick=", start);
  assert.ok(start >= 0 && end > start, 'load the production send handler');
  vm.runInNewContext(script.slice(start, end), ctx);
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

test('the activity list distinguishes refusals, failed tools and successful calls', async () => {
  const ctx = {};
  require('node:vm').runInNewContext(await read('chat-tool-activity.js'), ctx);
  assert.equal(ctx.activityStatus('被拒绝', '未授权').text, '被拒绝');
  assert.equal(ctx.activityStatus('失败', '工具内部故障：读取失败').text, '工具内部故障');
  assert.equal(ctx.activityStatus('成功').className, 'success');
});

test('accepted voice appears before transcription and canonical delivery reuses the preview', async () => {
  const vm = require('node:vm');
  const script = await read('chat.js');
  let node, rendered = 0, updated = 0;
  const pendingTextBubbles = new Map();
  const ctx = {
    displayedEventIds: new Set(), pendingTextBubbles, findVoiceBubble: id => node?.dataset.mediaId === id ? node : undefined,
    scrollIfFollowing: fn => fn(), updateVoiceMessage: () => updated++,
    takePendingText: id => {const item = pendingTextBubbles.get(id); pendingTextBubbles.delete(id); return item},
    discardVoiceDraft: () => {throw new Error('canonical voice should keep its pending bubble')},
    add: (kind,text,event,pending) => {
      rendered++;
      if (pending === true) node = {dataset:{requestId:event.request_id,mediaId:event.media.id},querySelector:()=>({})};
      else {assert.equal(pending,node); node.dataset.messageId=event.message_id}
      return node;
    },
  };
  vm.runInNewContext(script.slice(script.indexOf('function showEvent('),script.indexOf('function pendingCard(')),ctx);
  const media={id:'voice1',kind:'voice'};
  ctx.showEvent({kind:'voice_status',media,request_id:'voice-send-voice1'});
  const preview=node;
  assert.equal(pendingTextBubbles.get('voice-send-voice1'),preview);
  ctx.showEvent({kind:'voice_status',media:{...media,transcription_pending:true}});
  assert.equal(updated,1);
  ctx.showEvent({kind:'voice_status',media:{...media,transcription_error:'failed'}});
  assert.equal(pendingTextBubbles.size,0);
  assert.equal(node,preview);
  delete node.dataset.requestId;
  ctx.showEvent({kind:'voice_status',media,request_id:'voice-send-voice1'});
  assert.equal(node.dataset.requestId,'voice-send-voice1');
  assert.equal(pendingTextBubbles.get('voice-send-voice1'),preview);
  ctx.showEvent({kind:'user',media,request_id:'voice-send-voice1',message_id:'voice-send-voice1'});
  assert.equal(node,preview);
  assert.equal(rendered,2);
  assert.equal(pendingTextBubbles.size,0);
});

test('reply dots mark a processing message read for every media type', async () => {
  const vm = require('node:vm');
  for(const type of ['text','voice','image']){
    const owner={dataset:{messageId:type,processing:'true'},classList:{contains:()=>false},after(node){this.nextElementSibling=node}};
    const ctx={col:{querySelectorAll:()=>[owner]},document:{createElement:()=>({})},
      typing:{dataset:{kind:'reply'},children:[{},{}]},scrollIfFollowing:fn=>fn()};
    vm.runInNewContext(await read('chat-receipts.js'),ctx);
    ctx.syncMessageReceipt();
    assert.equal(owner.dataset.readShown,'true');
    assert.equal(owner.nextElementSibling.textContent,'\u5df2\u8bfb');
  }
});
