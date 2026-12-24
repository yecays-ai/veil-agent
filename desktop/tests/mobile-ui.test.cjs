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

test('shared bubble motion pairs a confirmed local send and the first reply with their source geometry', () => {
  const effects = [], callbacks = [];
  let reduced = false;
  const bounds = (left, top, width, height) => ({left, top, width, height, right:left+width, bottom:top+height});
  const source = bounds(18, 640, 300, 40), dots = bounds(36, 495, 38, 24);
  const box = {getBoundingClientRect: () => source};
  const log = {clientHeight:600, scrollHeight:800, scrollTop:200, getBoundingClientRect: () => bounds(0, 40, 390, 600)};
  const typing = {querySelector: () => ({getBoundingClientRect: () => dots})};
  const context = {
    document: {getElementById: () => null, hidden:false},
    window: {addEventListener() {}, matchMedia: () => ({matches: reduced})},
    box, log, typing, col:{lastElementChild:null}, performance:{now:() => 1000}, requestAnimationFrame:fn => callbacks.push(fn),
  };
  vm.runInNewContext(fs.readFileSync(path.join(__dirname, '../chat-bubbles.js'), 'utf8'), context);
  const user = {kind:'user', request_id:'local-send'};
  const assistant = {kind:'assistant'};
  const render = () => ({
    isConnected:true, getBoundingClientRect: () => bounds(80, 530, 160, 44),
    animate: (keyframes, options) => effects.push({keyframes, options})
  });
  const paint = () => callbacks.splice(0).forEach(fn => fn());
  context.rememberBubbleOrigin('local-send');
  context.renderBubbleWithMotion({...user, request_id:'another-device'}, render, true);
  paint();
  assert.equal(effects.length, 0);
  context.renderBubbleWithMotion(user, render); // A just-sent receipt can arrive in the initial poll.
  context.renderBubbleWithMotion(user, render, true);
  paint();
  assert.equal(effects.length, 1);
  assert.equal(effects[0].keyframes[0].transformOrigin, 'right center');
  assert.match(effects[0].keyframes[0].transform,/translate\(78px,96px\)/);
  context.renderBubbleWithMotion(assistant, render);
  context.renderBubbleWithMotion(assistant, render, true);
  context.renderBubbleWithMotion(assistant, render, 'first-reply');
  paint();
  assert.equal(effects.length, 2);
  assert.equal(effects[1].keyframes[0].transformOrigin, 'left center');
  assert.match(effects[1].keyframes[0].transform,/translate\(-44px,-45px\)/);
  const photo = {kind:'user', request_id:'photo-send',media:{id:'image'}};
  context.rememberBubbleOrigin(photo.request_id,{getBoundingClientRect:()=>bounds(25,575,40,40)});
  context.renderBubbleWithMotion(photo,render,true);
  paint();
  assert.match(effects[2].keyframes[0].transform,/translate\(-92px,43px\)/);
  log.scrollTop = 0;
  context.renderBubbleWithMotion(assistant, render, 'first-reply');
  log.scrollTop = 200;
  reduced = true;
  context.renderBubbleWithMotion(assistant, render, 'first-reply');
  paint();
  assert.equal(effects.length, 3);
});

test('a pending phone reply keeps inspection available and shows acknowledged processing without waiting for the keyboard to close', () => {
  const make = () => ({dataset:{},children:[],setAttribute(){}, querySelector(){return null}, remove(){}, append(...kids){this.children.push(...kids)}, appendChild(kid){this.children.push(kid)}});
  let keyboard = false, editing = true, acknowledged = false;
  const nodes = new Map();
  const edit = {disabled:false}, inspect = {disabled:false};
  const context={
    messageActionLayer:{querySelectorAll:selector=>selector==='[data-requires-idle]'?[edit]:[edit,inspect]},
    window:{veilMobile:{isEditingDraft:()=>editing},addEventListener(){}},
    document:{getElementById:()=>null, documentElement:{classList:{contains:()=>keyboard}},createElement:make},
    $:id=>{if(!nodes.has(id))nodes.set(id,make());return nodes.get(id)},
    box:{value:''},sendBtn:make(),voiceHold:make(),col:make(),typing:null,chatComposer:{isOpen:()=>Boolean(context.composerPanel||context.window.veilMobile.isEditingDraft?.())},
    messageReceipt:null,replyDotsReady:()=>acknowledged,
    busy:false,revealQueue:[],selectedImages:[],transcribingVoice:false,stopping:false,stopped:false,
    sending:false,choosingImage:false,voiceSending:false,voiceRecorder:null,
    voicePermissionPending:false,scrollIfFollowing:action=>action(),
  };
  vm.runInNewContext(fs.readFileSync(path.join(__dirname,'../chat-bubbles.js'),'utf8'),context);
  vm.runInNewContext('messageActionLayer=globalThis.messageActionLayer',context);
  context.setBusy(true);
  assert.equal(context.typing,null, 'do not show dots before processing is acknowledged');
  assert.equal(edit.disabled,true);
  assert.equal(inspect.disabled,false);
  editing=false;
  keyboard=true; acknowledged=true;
  context.setBusy(true);
  assert.equal(context.typing.children[1].children.length,3);
  keyboard=false;
  context.composerPanel='stickers';
  context.setBusy(true);
  assert.equal(context.typing.children[1].children.length,3);
  context.composerPanel=null;
  context.setBusy(true);
  assert.equal(context.typing.children[1].children.length,3);
  context.setBusy(false);
  assert.equal(context.typing,null);
  assert.equal(edit.disabled,false);
});

test('phone push opens the existing app on approval and opens chat from cold start', async () => {
  const hooks = new Map(), opened = [], notices = [];
  const context = {
    URL,
    self: {
      location: {origin: 'https://phone.example'},
      addEventListener: (name, handler) => hooks.set(name, handler),
      registration: {showNotification: async (title, opts) => notices.push([title, opts])},
      clients: {matchAll: async () => [], openWindow: async url => opened.push(url)},
    },
    caches: {open: async () => ({match: async () => ({text: async () => 'https://phone.example/mobile/?t=local'})})},
  };
  vm.runInNewContext(fs.readFileSync(path.join(__dirname, '../mobile-push-sw.js'), 'utf8'), context);
  const run = (event, args) => new Promise((resolve, reject) =>
    hooks.get(event)({...args, waitUntil: promised => promised.then(resolve, reject)}));
  for (const kind of ['chat', 'chat', 'approval']) {
    await run('push', {data: {json: () => ({kind, title: 'Peter', body: kind, approval: kind === 'approval' ? 'aaaaaaaaaaaa' : undefined})}});
  }
  assert.equal(notices.length, 3);
  assert.ok(notices.every(([, opts]) => !opts.tag));
  await run('notificationclick', {notification: {close() {}, data: notices[0][1].data}});
  assert.equal(opened[0], 'https://phone.example/mobile/?t=local&from_push=chat');
  const existing = [];
  context.self.clients.matchAll = async () => [{
    url: 'https://phone.example/mobile/?t=local',
    postMessage: ({route}) => existing.push(route),
    navigate: async url => { existing.push(url); return {focus: async () => existing.push('focused')}; },
  }];
  await run('notificationclick', {notification: {close() {}, data: notices[2][1].data}});
  assert.deepEqual(existing, ['approval=aaaaaaaaaaaa', 'https://phone.example/mobile/?t=local&from_push=approval%3Daaaaaaaaaaaa', 'focused']);
  assert.equal(opened.length, 1);
});

test('first enable requests iPhone permission and removing a stale subscription stays off', async () => {
  const settings = {public_key: 'BAE', subscribed: false, binding: null};
  const calls = [], element = () => ({});
  const panel = element(), toggle = element(), status = element();
  const elements = {'#phone-web-push': panel, '#phone-push-toggle': toggle,
    '#phone-push-status': status};
  const endpoint = 'https://web.push.apple.com/fixture', binding = require('node:crypto').createHash('sha256').update(endpoint).digest('hex');
  const subscription = {endpoint, options: {applicationServerKey: Uint8Array.of(4,1)},
    toJSON: () => ({endpoint}), unsubscribe: async () => calls.push('unsubscribe')};
  const registration = {pushManager: {
    getSubscription: async () => null,
    subscribe: async () => { calls.push('subscribe'); return subscription; },
  }};
  const Notification = {permission: 'default', requestPermission: async () => {
    calls.push('permission'); Notification.permission = 'granted'; return Notification.permission;
  }};
  const context = {
    URL, URLSearchParams, Uint8Array, Notification, atob, Response, TextEncoder, crypto: {subtle: {digest: async (_, raw) => require('node:crypto').createHash('sha256').update(raw).digest()}},
    addEventListener() {}, isSecureContext: true, matchMedia: () => ({matches: true}),
    location: {origin: 'https://phone.example', search: '?t=local', href: 'https://phone.example/mobile/?t=local'},
    navigator: {serviceWorker: {addEventListener() {}, register: async () => {}, ready: Promise.resolve(registration)}},
    caches: {open: async () => ({put: async () => calls.push('cache')}), delete: async () => calls.push('clear')},
    document: {documentElement: {classList: {contains: () => true}}, querySelector: id => elements[id]},
    window: {PushManager: true, veilDesktop: {request: async (_, body) => {
      if (!body) return {ok: true, data: settings};
      calls.push(body.subscription ? 'register' : 'remove');
      settings.binding = body.subscription ? binding : null;
      settings.subscribed = Boolean(settings.binding);
      return {ok: true, data: settings};
    }}},
  };
  const bridge = fs.readFileSync(path.join(__dirname, '../mobile-bridge.js'), 'utf8');
  vm.runInNewContext(bridge, context);
  await new Promise(resolve => setImmediate(resolve));
  assert.equal(toggle.disabled, false);
  await toggle.onchange();
  assert.deepEqual(calls, ['permission', 'subscribe', 'cache', 'register']);
  assert.equal(toggle.checked, true);
  assert.equal(status.hidden, true);
  assert.ok(!bridge.includes('phone-push-test'));
  await toggle.onchange();
  assert.deepEqual(calls.slice(-3), ['remove', 'clear', 'unsubscribe']);
  assert.equal(toggle.checked, false);
  settings.subscribed = true;
  settings.binding = 'a'.repeat(64);
  registration.pushManager.getSubscription = async () => subscription;
  vm.runInNewContext(bridge, context);
  await new Promise(resolve => setImmediate(resolve));
  assert.equal(toggle.checked, false, 'a different server binding is not this phone');
  assert.equal(calls.at(-1), 'unsubscribe', 'opening another installation does not rebind it');
  await toggle.onchange();
  assert.equal(calls.at(-1), 'register');
  assert.equal(toggle.checked, true);
  assert.equal(calls.filter(call => call === 'permission').length, 1);

  settings.subscribed = false; // Apple invalidated the endpoint; only the browser still has it.
  Notification.permission = 'granted';
  registration.pushManager.getSubscription = async () => ({
    options: {applicationServerKey: Uint8Array.of(4,1)},
    unsubscribe: async () => calls.push('drop-expired'),
    toJSON() { throw Error('expired subscription must not be re-used'); },
  });
  vm.runInNewContext(bridge, context);
  await new Promise(resolve => setImmediate(resolve));
  await toggle.onchange();
  assert.deepEqual(calls.slice(-4), ['drop-expired', 'subscribe', 'cache', 'register']);
  assert.equal(toggle.checked, true);

  settings.subscribed = true;
  settings.binding = 'a'.repeat(64);
  registration.pushManager.getSubscription = async () => ({
    options: {applicationServerKey: null},
    unsubscribe: async () => calls.push('drop-keyless'),
  });
  vm.runInNewContext(bridge, context);
  await new Promise(resolve => setImmediate(resolve));
  assert.equal(calls.at(-1), 'drop-keyless');
  assert.equal(toggle.disabled, false);
  assert.equal(toggle.checked, false);
  await toggle.onchange();
  assert.deepEqual(calls.slice(-3), ['subscribe', 'cache', 'register']);
});


test('left swipe tracks distance, eases at the edge and releases message times', async () => {
  const fs = require('node:fs/promises');
  const path = require('node:path');
  const vm = require('node:vm');
  const source = await fs.readFile(path.join(__dirname,'../mobile-bridge.js'),'utf8');
  const listeners = new Map(), props = new Map(), classes = new Set();
  const log = {addEventListener: (name, fn) => listeners.set(name, fn), setPointerCapture() {},
    style: {setProperty: (k,v) => props.set(k,v), removeProperty: k => props.delete(k)},
    classList: {add: x => classes.add(x), remove: x => classes.delete(x)}};
  const col = {getBoundingClientRect: () => ({right:390}), querySelectorAll: () => []};
  const context = {document: {getElementById: id => id === 'log' ? log : col},
    window: {addEventListener: (name, fn) => listeners.set(name,fn)}};
  const start = source.indexOf("  const log = document.getElementById('log');");
  const end = source.indexOf('  const viewport = window.visualViewport;',start);
  vm.runInNewContext(source.slice(start,end),context);
  const fire = (name,x,y) => listeners.get(name)({pointerId:1,isPrimary:true,pointerType:'touch',clientX:x,clientY:y});
  const shift = () => Number.parseFloat(props.get('--message-clock-shift'));
  fire('pointerdown',250,100);
  fire('pointermove',230,100); assert.equal(shift(),13);
  fire('pointermove',180,100); assert.ok(shift()>44&&shift()<56);
  assert.equal(props.get('--message-clock-opacity'),1);
  fire('pointerup',180,100); assert.equal(props.size,0); assert.equal(classes.size,0);
  fire('pointerdown',250,100);fire('pointermove',240,145);
  fire('pointermove',150,145);assert.equal(props.size,0);
});

test('a covered phone chat does not claim the underlying messages were seen', () => {
  const source = fs.readFileSync(path.join(__dirname, '../mobile-bridge.js'), 'utf8');
  const start = source.indexOf('  function phoneView()');
  const end = source.indexOf('  const request =', start);
  const bounds = { top: 100, bottom: 300, height: 200 };
  const bubble = { dataset: { pushEvent: 19 }, classList: { contains: () => false },
    getBoundingClientRect: () => ({ top: 150, bottom: 175, height: 25 }) };
  const toast = { dataset: { pushEvent: 20 }, classList: { contains: name => name === 'toast' },
    getBoundingClientRect: () => ({ top: 75, bottom: 95, height: 20 }) };
  const modal = { visible: false, style: {visibility: 'visible', opacity: '1'},
    getClientRects() { return this.visible ? [bounds] : []; } };
  let nativeOpen = false, launcherOpen = false, ariaModal = [modal];
  const log = {scrollHeight: 500, clientHeight: 200, scrollTop: 100, getBoundingClientRect: () => bounds};
  const context = {
    document: {
      visibilityState: 'visible', body: {dataset: {currentPage: 'chat'}},
      documentElement:{classList:{contains:name=>name==='mobile-apps-open'&&launcherOpen}},
      querySelector: () => log,
      querySelectorAll: selector => selector === '[data-push-event]' ? [bubble, toast] :
        selector === 'dialog[open], [aria-modal="true"]' ? [...ariaModal, ...(nativeOpen ? [modal] : [])] : [],
    },
    getComputedStyle: node => node.style,
    innerHeight: 844,
  };
  vm.runInNewContext(source.slice(start, end), context);
  assert.equal(context.phoneView(), ':chat:19,20', 'hidden modal must not block actual exposure');
  launcherOpen=true;assert.equal(context.phoneView(),':other');launcherOpen=false;
  modal.visible = true;
  assert.equal(context.phoneView(), ':chat:', 'image lightbox covers the chat without claiming a visible message');
  modal.style.visibility = 'hidden';
  assert.equal(context.phoneView(), ':chat:19,20');
  modal.style.visibility = 'visible'; modal.style.opacity = '0';
  assert.equal(context.phoneView(), ':chat:19,20');
  modal.style.opacity = '1'; ariaModal = []; nativeOpen = true;
  assert.equal(context.phoneView(), ':chat:', 'native settings or inspection dialog covers chat without claiming a visible message');
  nativeOpen = false;
  assert.equal(context.phoneView(), ':chat:19,20', 'closing dialog restores normal receipts');
  log.scrollTop = 300;
  assert.equal(context.phoneView(), ':live:19,20', 'only the newest section can acknowledge a queued message');
});

test('bookkeeping and profile reuse the local app and its restricted API bridge', async () => {
  const nodes=new Map();
  const replies=[], requests=[];
  const contentWindow={postMessage(message){replies.push(message)}};
  const make=()=>({children:[],contentWindow,setAttribute(k,v){this[k]=v},getAttribute(k){return this[k]},replaceChildren(child){child.parentElement=this;this.children=[child]}});
  const $=id=>{if(!nodes.has(id))nodes.set(id,make());return nodes.get(id)};
  const body={dataset:{currentPage:'me'}};
  let onMessage, mobile=false;
  const context={document:{body,documentElement:{classList:{contains:()=>mobile}},createElement:make},$,getComputedStyle:()=>({getPropertyValue:name=>name==='--window-alpha'?'0.65':''}),window:{addEventListener(type,fn){assert.equal(type,'message');onMessage=fn},veilDesktop:{request:async(path,body)=>{requests.push([path,body===undefined?null:JSON.parse(JSON.stringify(body))]);return {ok:true,path}}}}};
  vm.runInNewContext(fs.readFileSync(path.join(__dirname,'../chat-wallet.js'),'utf8'),context);
  context.bindWallet();
  context.openBookkeeping();
  const frame=$('me-bookkeeping-host').children[0];
  assert.equal(frame.src,'bookkeeping/dist/index.html?view=wallet&member=lan');
  assert.equal(frame.referrerPolicy,'no-referrer');
  body.dataset.currentPage='bookkeeping';context.openBookkeeping();
  assert.equal($('ledger-bookkeeping-host').children[0],frame);
  assert.equal(frame.src,'bookkeeping/dist/index.html?view=home');
  frame.onload();
  assert.equal(replies.at(-1).type,'bookkeepingRefresh');
  assert.equal(replies.at(-1).alpha,0.65);
  mobile=true;context.refreshBookkeeping();assert.equal(replies.at(-1).alpha,1);
  const request=(source,path,id,body)=>onMessage({source,data:{type:'bookkeepingRequest',path,id,body}});
  const before=replies.length;
  await request({},'/api/bookkeeping','foreign');
  assert.equal(replies.length,before);
  assert.equal(requests.length,0);
  await request(frame.contentWindow,'/api/bookkeeping','valid');
  assert.equal(replies.at(-1).id,'valid');
  assert.equal(replies.at(-1).result.path,'/api/bookkeeping');
  assert.equal(replies.at(-1).type,'bookkeepingResponse');
  await request(frame.contentWindow,'/api/send','denied');
  assert.equal(replies.at(-1).id,'denied');
  assert.equal(replies.at(-1).result.status,400);
  body.dataset.currentPage='bookkeeping';context.openBookkeeping('api_budget');
  assert.equal($('ledger-bookkeeping-host').children[0],frame);
  assert.equal(frame.src,'bookkeeping/dist/index.html?view=api_budget');
  await request(frame.contentWindow,'/api/models','budget',{limits:{daily_cny:'5'}});
  assert.equal(replies.at(-1).result.ok,true);
  await request(frame.contentWindow,'/api/models','unrelated',{use:{peter:'other'}});
  assert.equal(replies.at(-1).result.status,400);
  assert.deepEqual(requests,[['/api/bookkeeping',null],['/api/models',{limits:{daily_cny:'5'}}]]);
});
