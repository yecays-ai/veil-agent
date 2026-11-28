'use strict';
const { test } = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

const brainSource = fs.readFileSync(path.join(__dirname, '..', 'workspace-brain.js'), 'utf8');

class Element {
  constructor(tag) {
    this.tag = tag; this.children = []; this.style = {}; this.dataset = {};
    this.listeners = {}; this.className = ''; this.textContent = ''; this.value = '';
    this.hidden = false; this.disabled = false; this.checked = false; this.type = '';
    this.classList = { add() {}, remove() {}, toggle() {} };
  }
  get firstChild() { return this.children[0]; }
  append(...children) { this.children.push(...children); }
  prepend(...children) { this.children.unshift(...children); }
  replaceChildren(...children) { this.children = children; }
  setAttribute(name, value) { this[name] = value; }
  addEventListener(name, fn) { this.listeners[name] = fn; }
  remove() {}
  querySelector() { return null; }
  querySelectorAll() { return []; }
  scrollIntoView() {}
}
function texts(node) {
  const own = node && node.textContent ? [String(node.textContent)] : [];
  return own.concat(...(node.children || []).map(texts));
}

test('Brain Home renders the live P7 card with effective state and revision save', async () => {
  const document = {
    createElement: tag => new Element(tag),
    getElementById: () => null, querySelector: () => null, querySelectorAll: () => [],
    body: new Element('body'), addEventListener() {}, removeEventListener() {},
  };
  const window = { confirm: () => false };
  vm.runInNewContext(brainSource, { window, document, navigator: {} });
  const host = new Element('section');
  const request = async (url) => {
    const target = String(url);
    if (target.includes('/api/brain/experience-injection')) return {
      ok: true, status: 200, json: async () => ({
        available: true, settings_revision: 2,
        settings: { enabled: true, allow_in_autonomy: true, allow_tool_step_recheck: true,
          auto_promote_objective: false, auto_promote_commitment: false, semantic_gate_enabled: false },
        effective: { code: 'enabled_ready', status_text: '已开启 · 1 条可触发', reason: '下一轮对话按情境匹配注入' },
        counts: { total: 1, confirmed: 1, uncertain: 0, outdated: 0, vetoed: 0, trials: 0 },
        budget: { gate_enabled: false, gate_spent_cny: 0, gate_daily_cap_cny: 0.02 },
      }),
    };
    if (target.includes('/api/brain/consolidation')) return { ok: true, status: 200, json: async () => ({ available: false }) };
    if (target.includes('/api/brain/memory-weights')) return { ok: true, status: 200, json: async () => ({ available: false }) };
    if (target.includes('/api/brain/overview')) return {
      ok: true, status: 200, json: async () => ({
        counts: { active: 1, pinned: 0, archived: 0, events_total: 0, events_pending_story: 0,
          events_pending_review: 0, week_added: 0, pending_vector: 0, tombstones: 0, week_updated: 0 },
        health_summary: {}, layers: [], recall_association: null,
      }),
    };
    return { ok: true, status: 200, json: async () => ({ summary: {}, days: [] }) };
  };
  await window.veilBrain.renderPage('brain-home', host, request);
  const out = texts(host).join('\n');
  assert.match(out, /情境经验注入（P7）/);
  assert.match(out, /已开启 · 1 条可触发/);
  assert.match(out, /总开关（默认关闭）/);
  assert.match(out, /客观实证晋升（≥2 次独立成功）/);
  assert.match(out, /配置版本 2/);
});
