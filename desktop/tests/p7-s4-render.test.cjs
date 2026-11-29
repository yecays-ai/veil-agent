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

function harness(request) {
  const document = {
    createElement: tag => new Element(tag),
    getElementById: () => null, querySelector: () => null, querySelectorAll: () => [],
    body: new Element('body'), addEventListener() {}, removeEventListener() {},
  };
  const window = { confirm: () => false };
  vm.runInNewContext(brainSource, { window, document, navigator: {}, URL, URLSearchParams, Blob, TextEncoder });
  return { window, document, request };
}

test('Brain Cognition renders the P7 provenance controls for a returned candidate', async () => {
  const candidate = {
    id: 'exp-abc', kind: 'tool_lesson', experience_type: 'success',
    domain: 'work_method', status: 'confirmed', origin_evidence_tier: 'L2_objective_action',
    promoted_by: 'objective_corroboration', trigger_condition: 'when export fails',
    guidance: 'read the file first', reason: 'two runs', evidence_refs: ['tool:c1'],
    exceptions: ['when path verified'], locked: false, verification: { exposed_count: 2, positive_outcomes: 2 },
  };
  const request = async url => {
    const target = String(url);
    if (target.includes('/api/brain/consolidation')) return { ok: true, status: 200, json: async () => ({
      available: true, effective: { code: 'active', status_text: '已启用' }, budget: {},
      settings: { enabled: true }, experience_candidates: [candidate],
      pending_cognition_updates: [], recent_runs: [], totals: {}, p7_interface: { counts: {} },
    }) };
    return { ok: true, status: 200, json: async () => ({ items: [], summary: {}, days: [] }) };
  };
  const { window, request: req } = harness(request);
  const host = new Element('section');
  await window.veilBrain.renderPage('brain-cognition', host, req);
  const out = texts(host).join('\n');
  assert.match(out, /来源、演化与反馈/);
  assert.match(out, /成功经验/);
  assert.match(out, /read the file first/);
  assert.match(out, /驳回|否决/);
});

test('Brain Recall renders the real P7 slot diagnostics', async () => {
  const request = async url => {
    const target = String(url);
    if (target.includes('/api/brain/recall-turns')) return { ok: true, status: 200, json: async () => ({
      items: [], total: 0, page: 1, limit: 20, trends: [],
    }) };
    if (target.includes('/api/brain/p7-recall')) return { ok: true, status: 200, json: async () => ({
      available: true, count: 1, items: [{
        request_id: 'req-p7', time: '2026-11-29T03:00:00+08:00', status: 'injected',
        selected: 1, used_tokens: 80, budget_tokens: 600, provider_selected: 2,
        candidate_pool: 2, item_limit: 2,
        candidates: [
          { id: 'exp-abc', decision: 'selected', score: 0.83,
            channels: { semantic: 0.7, signal: 0.9, lexical: 0.5 }, reasons: [] },
          { id: 'exp-drop', decision: 'filtered', score: 0.2, channels: {}, reasons: ['threshold'] },
        ],
        filter_reasons: ['filtered_cooldown'], injected_items: [{
          id: 'exp-abc', status: 'confirmed', tier: 'L2_objective_action', match_score: 0.83,
          trigger_condition: 'when export fails', guidance: 'read the file first',
        }], trial: null, delivery: [{ event_type: 'delivery_sent', exp_id: 'exp-abc' }],
      }],
    }) };
    return { ok: true, status: 200, json: async () => ({ items: [], summary: {}, days: [] }) };
  };
  const { window, request: req } = harness(request);
  const host = new Element('section');
  await window.veilBrain.renderPage('brain-recall', host, req);
  await new Promise(resolve => setTimeout(resolve, 10));
  const out = texts(host).join('\n');
  assert.match(out, /P7 召回与注入诊断/);
  assert.match(out, /req-p7/);
  assert.match(out, /read the file first/);
  assert.match(out, /delivery_sent/);
  assert.match(out, /候选召回/);
  assert.match(out, /exp-drop/);
});

test('Brain Health renders the H-8 P7 probes with evidence and action entry', async () => {
  const h8 = {
    id: 'H-8', title: '运行期召回、整理与注入异常统计', severity: 'warn',
    status_label: '1 项需关注', impact: 'P7 自动体检 9 项', object: 'logs',
    basis: '日志', source: 'runtime', confidence: '高可信', scope: 'current', evidences: [],
    p7_checks: {
      checked: 9, warnings: 1,
      items: [{ id: 'P7-2', title: '已失效证据继续参与注入', severity: 'error',
        status_label: '1 条失效经验仍被注入', reason: '候选已悬置',
        evidences: ['exp-1:req-1'], action: '召回与注入 → 打开对应请求' }],
    },
  };
  const request = async url => {
    const target = String(url);
    if (target.includes('/api/brain/health/settings')) return { ok: true, status: 200, json: async () => ({
      settings: { enabled: true, schedule: 'manual_only' },
    }) };
    if (target.includes('/api/brain/health')) return { ok: true, status: 200, json: async () => ({
      report: { generated_at: '2026-11-29T04:00:00+08:00', checks: [h8],
        summary: { good: 8, warn: 1, error: 0 } },
      settings: { enabled: true, schedule: 'manual_only' },
    }) };
    return { ok: true, status: 200, json: async () => ({ items: [], summary: {}, days: [] }) };
  };
  const { window, request: req } = harness(request);
  const host = new Element('section');
  await window.veilBrain.renderPage('brain-health', host, req);
  await new Promise(resolve => setTimeout(resolve, 10));
  const out = texts(host).join('\n');
  assert.match(out, /P7 自动体检/);
  assert.match(out, /P7-2/);
  assert.match(out, /1 条失效经验仍被注入/);
  assert.match(out, /处理入口/);
});
