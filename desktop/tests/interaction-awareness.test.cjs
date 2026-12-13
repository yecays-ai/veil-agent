const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

const DESKTOP = path.join(__dirname, '..');

function makeElement(tag) {
  const classes = new Set();
  const children = [];
  const listeners = new Map();
  const el = {
    tagName: tag.toUpperCase(),
    dataset: {},
    attributes: {},
    textContent: '',
    innerHTML: '',
    title: '',
    value: '',
    className: '',
    children,
    classList: {
      add(...names) { names.forEach(n => classes.add(n)); el.className = [...classes].join(' '); },
      remove(...names) { names.forEach(n => classes.delete(n)); el.className = [...classes].join(' '); },
      toggle(name, force) {
        const on = force === undefined ? !classes.has(name) : !!force;
        if (on) classes.add(name); else classes.delete(name);
        el.className = [...classes].join(' ');
        return on;
      },
      contains(name) { return classes.has(name); },
    },
    setAttribute(k, v) { this.attributes[k] = String(v); },
    appendChild(child) { children.push(child); child.parentNode = el; return child; },
    replaceChildren(...next) { children.length = 0; next.forEach(c => this.appendChild(c)); },
    remove() {
      if (!this.parentNode) return;
      const idx = this.parentNode.children.indexOf(this);
      if (idx >= 0) this.parentNode.children.splice(idx, 1);
    },
    querySelector(sel) {
      const cls = sel.replace(/^:scope\s*>\s*/, '').replace(/^\./, '');
      return children.find(c => c.className.split(/\s+/).includes(cls)) || null;
    },
    addEventListener(type, fn) {
      if (!listeners.has(type)) listeners.set(type, []);
      listeners.get(type).push(fn);
    },
    dispatch(type) {
      for (const fn of listeners.get(type) || []) fn();
    },
  };
  return el;
}

function loadInteractions(apiSpy) {
  const timers = [];
  const sandbox = {
    window: { veilIcon: (name) => `<svg data-icon="${name}"></svg>` },
    document: { createElement: makeElement },
    api: apiSpy,
    characterName: () => 'Peter',
    composingClientId: 'client-test',
    notify: () => {},
    findMessageBubble: () => null,
    setTimeout: (fn) => { timers.push(fn); return timers.length; },
    clearTimeout: () => {},
  };
  sandbox.globalThis = sandbox;
  const src = fs.readFileSync(path.join(DESKTOP, 'chat-interactions.js'), 'utf8');
  vm.runInNewContext(src, sandbox, { filename: 'chat-interactions.js' });
  return { api: sandbox.window.veilInteractions, timers };
}

test('single reaction renders as a subtle sticker without showing count 1; shared reaction shows count 2', () => {
  const { api } = loadInteractions(async () => ({ ok: true, json: async () => ({ ok: true, reactions: {} }) }));
  const bubble = makeElement('div');
  bubble.dataset.messageId = 'm1';

  api.renderReactions(bubble, { character: '❤️' });
  assert.equal(bubble.classList.contains('has-reactions'), true);
  const tray = bubble.querySelector(':scope > .msg-reactions');
  assert.equal(tray.children.length, 1);
  // Single reaction: emoji span only, no count "1".
  assert.equal(tray.children[0].children.length, 1);
  assert.equal(tray.children[0].children[0].textContent, '❤️');

  // Both user and character react with the same emoji -> shows count 2.
  api.renderReactions(bubble, { user: '❤️', character: '❤️' });
  assert.equal(tray.children.length, 1);
  assert.equal(tray.children[0].children.length, 2);
  assert.equal(tray.children[0].children[1].textContent, '2');
});

test('reaction CSS mirrors lower inner corners between assistant (bottom-right) and user (bottom-left)', () => {
  const css = fs.readFileSync(path.join(DESKTOP, 'chat.css'), 'utf8');
  assert.match(css, /\.msg\.assistant\s*>\s*\.msg-reactions\{[^}]*right:-4px/);
  assert.match(css, /\.msg\.user\s*>\s*\.msg-reactions\{[^}]*left:-4px/);
  assert.match(css, /\.msg-reactions\{[^}]*bottom:-11px/);
});

test('draft cancellation sends only boolean flag and never includes draft text', async () => {
  const calls = [];
  const { api, timers } = loadInteractions(async (url, body) => {
    calls.push({ url, body });
    return { ok: true, json: async () => ({ ok: true }) };
  });
  const box = makeElement('textarea');
  api.trackDraftInput(box);
  box.value = 'secret unsent draft';
  box.dispatch('input');
  box.value = '';
  box.dispatch('input');
  assert.equal(timers.length, 1);
  timers[0]();
  assert.equal(calls.length, 1);
  assert.equal(calls[0].url, '/api/composing');
  assert.deepEqual({ ...calls[0].body }, { composing: false, cancelled: true, client_id: 'client-test' });
  assert.equal(JSON.stringify(calls[0].body).includes('secret'), false);
});

test('quick reaction bar offers preset emojis plus expand button', () => {
  const { api } = loadInteractions(async () => ({ ok: true, json: async () => ({ ok: true, reactions: {} }) }));
  const bubble = makeElement('div');
  bubble.dataset.messageId = 'm2';
  const bar = api.buildReactionBar(bubble, () => {});
  const labels = bar.children.map(b => b.textContent);
  assert.deepEqual(labels, ['❤️', '😂', '🥺', '😡', '👍', '🫂', '➕']);
});

test('localStorage errors never prevent mounting veilInteractions and applyMessageUpdate syncs reactions/favorites', () => {
  const toggle = makeElement('input');
  const rootEl = makeElement('html');
  const sandbox = {
    window: { veilIcon: (name) => `<svg data-icon="${name}"></svg>` },
    document: { createElement: makeElement, getElementById: () => toggle, documentElement: rootEl },
    localStorage: { getItem() { throw new Error('denied'); }, setItem() { throw new Error('denied'); } },
    api: async () => ({ ok: true, json: async () => ({ ok: true }) }),
    characterName: () => 'Peter',
    composingClientId: 'client-test',
    notify: () => {},
    findMessageBubble: () => null,
    setTimeout: () => 1,
    clearTimeout: () => {},
  };
  sandbox.globalThis = sandbox;
  const src = fs.readFileSync(path.join(DESKTOP, 'chat-interactions.js'), 'utf8');
  vm.runInNewContext(src, sandbox, { filename: 'chat-interactions.js' });
  assert.equal(typeof sandbox.window.veilInteractions.applyMessageUpdate, 'function');

  const bubble = makeElement('div');
  bubble.dataset.messageId = 'm3';
  sandbox.window.veilInteractions.applyMessageUpdate(
    { message_id: 'm3', character_favorite: true, reactions: { character: '❤️' } },
    { findMessageBubble: () => bubble, updateFavoriteBadge: () => {} },
  );
  assert.equal(bubble.classList.contains('is-character-favorite'), true);
  assert.equal(bubble.classList.contains('has-reactions'), true);
});
