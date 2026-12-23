'use strict';
const { test } = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

const source = fs.readFileSync(path.join(__dirname, '..', 'chat-bubbles.js'), 'utf8');
const voiceSource = fs.readFileSync(path.join(__dirname, '..', 'chat-voice.js'), 'utf8');
const inspectionSource = fs.readFileSync(path.join(__dirname, '..', 'chat-inspection.js'), 'utf8');
function functionSource(start, end, text = source) {
  return text.slice(text.indexOf(start), text.indexOf(end));
}
const sandbox = {};
vm.runInNewContext(functionSource('function esc(s)', 'function formatAttachmentSize(') + voiceSource +
  functionSource('function memoryDisplay(raw)', 'async function readRawMemory(', inspectionSource) +
  '\nthis.render=render; this.memoryDisplay=memoryDisplay; this.formatVoiceTime=formatVoiceTime;', sandbox);

test('quote displays the referenced text as a bubble and keeps the answer separate', () => {
  const html = sandbox.render('> Peter：\n> First line\n> Second <line>\n\nmy reply');
  assert.match(html, /chat-quote-preview/);
  assert.match(html, /First line\nSecond &lt;line&gt;/);
  assert.match(html, /<\/span><\/span>my reply$/);
});

test('memory cards use content, creation time and at most three tags, not raw metadata', () => {
  const result = sandbox.memoryDisplay('---\ncreated: 2026-10-26T12:30:00+08:00\ntags:\n- one\n- two\n- three\n- four\nimportance: 5\n---\nFictional memory body');
  assert.equal(result.body, 'Fictional memory body');
  assert.equal(result.tags.join(','), 'one,two,three');
  assert.ok(result.date);
  assert.equal(sandbox.memoryDisplay('Plain memory').body, 'Plain memory');
});

test('the voice player reports playback and never renders unknown duration as zero', async () => {
  for (const unknown of [undefined, 0, NaN, Infinity, -1]) {
    assert.equal(sandbox.formatVoiceTime(unknown), '--:--');
  }
  assert.equal(sandbox.formatVoiceTime(0.38), '0:01');
  assert.equal(sandbox.formatVoiceTime(125.2), '2:05');
  const listening = [];
  const classes = new Set();
  const document = { createElement: tag => ({
    tag, parts: [], dataset: {}, listeners: {}, paused: true, currentTime: 0,
    addEventListener(name, handler) { this.listeners[name] = handler; },
    append(...items) { this.parts.push(...items); },
    appendChild(item) { this.parts.push(item); }, setAttribute() {},
    closest: () => ({ dataset: { messageId: 'voice-1' } }),
    classList: { toggle: (name, on) => on ? classes.add(name) : classes.delete(name) },
    async play() { this.paused = false; }, pause() { this.paused = true; },
  }) };
  const local = {
    characterName: () => 'Ghost', document, veilElement:(tag,_class,text)=>Object.assign(document.createElement(tag),{textContent:text}), window: { veilIcon: name => name,
      veilInteractions: { reportVoiceState: (...args) => listening.push(args) } },
    formatVoiceTime: sandbox.formatVoiceTime,
  };
  vm.runInNewContext(voiceSource, local);
  const bubble = local.createVoiceBubble('assistant', 'test', { localUrl: 'fixture.wav' });
  const clock = bubble.parts[0].parts[2];
  const audio = bubble.parts[1];
  const play = bubble.parts[0].parts[0];
  assert.equal(clock.textContent, '--:--');
  await play.onclick();
  assert.equal(play.innerHTML, 'pause');
  assert.ok(classes.has('playing'));
  await play.onclick();
  assert.equal(play.innerHTML, 'play');
  assert.ok(!classes.has('playing'));
  audio.onended();
  assert.deepEqual(listening, [['voice-1', 'played_partial'], ['voice-1', 'played_complete']]);
  audio.duration = 10;
  audio.listeners.loadedmetadata();
  assert.equal(clock.textContent, '0:10');
  audio.paused = false; audio.currentTime = 3;
  audio.listeners.timeupdate();
  assert.equal(clock.textContent, '0:07');
  audio.paused = true;
  audio.listeners.pause();
  assert.equal(clock.textContent, '0:07');
  audio.paused = false; audio.currentTime = 9.8;
  audio.listeners.timeupdate();
  assert.equal(clock.textContent, '0:00');
  audio.ended = true;
  audio.listeners.ended();
  assert.equal(clock.textContent, '0:10');
});

test('accepted cards have no follow-up action and the mini window uses its avatar as the only avatar control', () => {
  const cardSandbox = { document: { querySelectorAll: () => [] } };
  vm.runInNewContext(inspectionSource.slice(inspectionSource.indexOf('let identityNames=')) +
    functionSource('function cardRelation(card)', 'async function submitVirtualCardAction(') +
    '\napplyIdentity({character_name:"Ghost",user_name:"Mira"});', cardSandbox);
  assert.equal(cardSandbox.cardRelation({ type: 'transfer', sender: 'Mira' }), '转给 Ghost');
  assert.equal(cardSandbox.cardRelation({ type: 'transfer', sender: 'Lan' }), '转给 Ghost');
  assert.equal(cardSandbox.cardRelation({ type: 'gift', sender: 'assistant' }), 'Ghost 送来');
  assert.equal(cardSandbox.virtualCardActions({ type: 'gift', recipient: 'Mira', status: 'pending' }).length, 2);
  assert.equal(cardSandbox.virtualCardActions({ type: 'transfer', recipient: 'user', status: 'received' }).length, 0);
  assert.deepEqual(Array.from(cardSandbox.virtualCardActions({ type: 'gift', recipient: 'user', status: 'pending' }), x => x[0]), ['收下', '退回']);
  cardSandbox.applyIdentity({character_name:'Lan',user_name:'Peter'});
  assert.equal(cardSandbox.semanticRole('Lan'), 'user');
  assert.equal(cardSandbox.semanticRole('Peter'), 'character');
  assert.equal(cardSandbox.semanticRole('assistant'), 'character');
  assert.equal(cardSandbox.virtualCardActions({ type: 'gift', recipient: 'Peter', status: 'pending' }).length, 0);
  assert.equal(cardSandbox.virtualCardActions({ type: 'gift', recipient: 'Lan', status: 'pending' }).length, 2);
  const html = fs.readFileSync(path.join(__dirname, '..', 'chat.html'), 'utf8');
  assert.doesNotMatch(html, /id="detach-current-btn"|id="detached-avatar"/);
  assert.match(html, /id="detached-avatar-trigger"/);
});

test('mixed-language assistant bubbles are translated without queueing Chinese-only or media bubbles', () => {
  const browser = {
    document: { getElementById: () => null },
    localStorage: { getItem: () => null },
    window: { addEventListener() {} },
  };
  const bubbles = fs.readFileSync(path.join(__dirname, '..', 'chat-bubbles.js'), 'utf8');
  vm.runInNewContext(bubbles + '\nthis.queue = queueBubbleTranslation;', browser);
  const candidate = (text, type = 'assistant', mediaId = undefined) => {
    let eligible;
    browser.queue({classList:{contains:c=>c===type}, dataset:{mediaId},
      querySelector:()=>null, removeAttribute(){}, toggleAttribute:(_,value)=>{eligible=value}}, text);
    return eligible;
  };
  assert.equal(candidate('Ready for 午饭 yet?'), true);
  assert.equal(candidate('只要 it works 就行'), true);
  assert.equal(candidate('Ready for lunch?'), true);
  const tick=String.fromCharCode(96);
  assert.equal(candidate('Try '+tick+'go-ios'+tick+' again later.'), true);
  assert.equal(candidate('用 '+tick+'go-ios'+tick+' 看看'), false);
  assert.equal(candidate(tick+'go-ios'+tick), false);
  assert.equal(candidate('Run this:\n'+tick.repeat(3)+'\nprintln()\n'+tick.repeat(3)), true);
  assert.equal(candidate('See https://example.invalid when ready'), true);
  assert.equal(candidate('\U0001d470 \U0001d48e\U0001d48a\U0001d494\U0001d494 \U0001d49a\U0001d490\U0001d496'), true);
  assert.equal(candidate('等我一下，okay'), true);
  assert.equal(candidate('已经好了'), false);
  assert.equal(candidate('https://example.invalid.'), false);
  assert.equal(candidate('Ready for 午饭 yet?', 'user'), false);
  assert.equal(candidate('Ready for 午饭 yet?', 'assistant', 'fake-media'), false);
});

test('translation failures and long text are reported under their original bubbles', async () => {
  let calls=0;
  const browser = {
    document:{getElementById:()=>null,createElement:()=>({})},
    localStorage:{getItem:()=>'on'}, window:{addEventListener(){}},
    scrollIfFollowing:fn=>fn(),
    api:async()=>{calls++;return {ok:false,status:402,json:async()=>({code:'translation_provider_refused',status:402})}},
  };
  const bubbles=fs.readFileSync(path.join(__dirname,'..','chat-bubbles.js'),'utf8');
  vm.runInNewContext(bubbles+'\nthis.translate=translateVisibleBubble;',browser);
  const makeNode = text => ({isConnected:true,dataset:{messageText:text},querySelector:()=>null,
                           append(line){this.note=line.textContent}});
  const price=makeNode('Please translate this.');
  await browser.translate(price,price.dataset.messageText);
  assert.match(price.note,/\u989d\u5ea6\u6216\u4f59\u989d\u4e0d\u8db3/);
  const tooLong=makeNode('x'.repeat(3001));
  await browser.translate(tooLong,tooLong.dataset.messageText);
  assert.match(tooLong.note,/3000/);
  assert.equal(calls,1);
});

test('live replies start translation before reveal, share it with rendering and do not queue behind a slow bubble', async () => {
  let intersect;
  const started = new Map();
  const response = translated => ({ok:true, status:200, json:async()=>({translation:translated})});
  const browser = {
    document:{hidden:false,getElementById:()=>null,createElement:()=>({})},
    localStorage:{getItem:()=>'on'}, window:{addEventListener(){}},
    log:{scrollHeight:100,scrollTop:0,clientHeight:100},
    STICKER_MARK:/^\[表情包：/,
    IntersectionObserver:class{
      constructor(callback){intersect=callback}
      observe(){} unobserve(){} disconnect(){}
    },
    col:{querySelectorAll:()=>[]},
    scrollIfFollowing:fn=>fn(),
    api:(_, {text})=>new Promise(resolve=>{
      assert.ok(!started.has(text),'same original should share one request');
      started.set(text,resolve);
    }),
  };
  const bubbles = fs.readFileSync(path.join(__dirname, '..', 'chat-bubbles.js'), 'utf8');
  vm.runInNewContext(bubbles + '\nthis.prefetch=prefetchLiveBubble; this.queue=queueBubbleTranslation; this.toggle=setBubbleTranslationEnabled;', browser);
  const event = text => ({kind:'assistant',text});
  browser.prefetch({...event('A voice message'),media:{kind:'voice'}});
  browser.prefetch(event('[表情包：pack/hey]'));
  const phrases=['First slow message','Second fast message','Third message','Fourth queued message'];
  for(const phrase of phrases)browser.prefetch(event(phrase));
  assert.deepEqual([...started.keys()],phrases.slice(0,3));
  const bubble = text => {
    const attrs = new Set();
    return {isConnected:true,classList:{contains:c=>c==='assistant'},dataset:{messageText:text},
      removeAttribute:k=>attrs.delete(k),toggleAttribute:(k,v)=>v?attrs.add(k):attrs.delete(k),
      hasAttribute:k=>attrs.has(k),querySelector:()=>null,
      append(line){this.translation=line.textContent}};
  };
  const second=bubble(phrases[1]), first=bubble(phrases[0]);
  for(const target of [first,second])browser.queue(target,target.dataset.messageText);
  intersect([first,second].map(target=>({target,isIntersecting:true})));
  started.get(phrases[1])(response('第二句'));
  await new Promise(setImmediate);
  assert.equal(second.translation,'第二句');
  assert.equal(first.translation,undefined);
  assert.ok(started.has(phrases[3]));
  browser.toggle(false);
  for(const phrase of [phrases[0],...phrases.slice(2)])started.get(phrase)(response('不显示'));
  await new Promise(setImmediate);
  browser.prefetch(event('Must not translate'));
  assert.equal(started.size,4);
  assert.equal(first.translation,undefined);
});


test('virtual card receipts and actionable cards keep different controls in the same renderer', () => {
  class Element {
    constructor() {
      this.children = []; this.dataset = {}; this.textContent = '';
      this.classList = {add() {}, toggle() {}};
    }
    setAttribute() {}
    removeAttribute() {}
    get lastElementChild(){return this.children.at(-1)}
    cloneNode() { return Object.assign(new Element(), {className:this.className,children:this.children.slice(),dataset:{...this.dataset}}); }
    append(...children) { this.children.push(...children); }
    replaceChildren(...children) { this.children = children; }
    prepend(child) { this.children.unshift(child); }
    querySelector() { return null; }
  }
  const context = {
    document: {createElement: () => new Element()}, window: {veilIconify() {}},
    characterName: () => 'Ghost', semanticRole: value => value, multiSelect:false,
    openWorkspaceModal: (_title,_subtitle,build)=>build(context.detail=new Element(),()=>{}),
  };
  vm.runInNewContext(source.slice(source.indexOf('function updateFavoriteBadge(')), context);
  const bubble = new Element();
  const card = {type: 'transfer', recipient: 'user', sender: 'character', status: 'pending', amount: '22'};
  context.renderVirtualCard(bubble, card);
  const active = bubble.children[0];
  assert.equal(active.children[1].textContent, '¥22');
  assert.ok(!active.children.some(child => child.className === 'virtual-card-actions'));
  active.onclick();
  assert.deepEqual(context.detail.children.at(-1).children.map(button => button.textContent), ['收下', '退回']);
  context.renderVirtualCard(bubble, {...card, actor: 'user', action: 'receive'}, true);
  const receipt = bubble.children[0];
  assert.match(receipt.className, /virtual-card-event/);
  assert.equal(receipt.children[1].textContent, '¥22');
  assert.equal(receipt.children.at(-1).textContent, '虚拟转账');
  receipt.onclick();
  assert.equal(context.detail.children.length,1);
  assert.ok(!receipt.children.some(child => child.className === 'virtual-card-actions'));
});

test('a removed sticker still displays its original file in a past chat bubble', async () => {
  const urls = [];
  const element = () => ({
    children: [], appendChild(item) { this.children.push(item); }, classList: { add() {} },
  });
  const browser = {
    canLoadChatMedia: true,
    document: { createElement: element },
    window: { veilDesktop: { async stickerUrl(file) { urls.push(file); return file; } } },
  };
  vm.runInNewContext(source.slice(source.indexOf('const missingStickers='))
    + '\nthis.renderSticker=stickerBubble;', browser);
  const bubble = element();
  assert.equal(browser.renderSticker(bubble, '[\u8868\u60c5\u5305\uff1aold/dot]', async()=>({packs:[],history:{'[\u8868\u60c5\u5305\uff1aold/dot]':'original.svg'}})), true);
  await new Promise(resolve => setImmediate(resolve));
  assert.deepEqual(urls, ['original.svg']);
  assert.equal(bubble.children[0].children[1].src, 'original.svg');
});
