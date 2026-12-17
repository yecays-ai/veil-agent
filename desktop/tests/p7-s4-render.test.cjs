'use strict';
const { test } = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

const brainSource = ['chat-inspection.js', 'workspace-memory-editors.js', 'workspace-brain-diagnostics.js', 'workspace-brain.js']
  .map(file => fs.readFileSync(path.join(__dirname, '..', file), 'utf8')).join('\n');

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

test('Brain Home no longer requests or renders the old injection switch', async () => {
  const document = {
    createElement: tag => new Element(tag),
    getElementById: () => null, querySelector: () => null, querySelectorAll: () => [],
    body: new Element('body'), addEventListener() {}, removeEventListener() {},
  };
  const window = { confirm: () => false };
  vm.runInNewContext(brainSource, { characterName: () => 'Ghost', userName: () => 'Lan', window, document, navigator: {} });
  const host = new Element('section');
  const requested = [];
  const request = async (url) => {
    const target = String(url);
    requested.push(target);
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
  assert.ok(requested.some(url => url.includes('/api/brain/overview')));
  assert.ok(!requested.some(url => url.includes('/api/brain/experience-injection')));
  const out = texts(host).join('\n');
  assert.doesNotMatch(out, /情境经验注入（P7）/);
});

function harness(request) {
  const document = {
    createElement: tag => new Element(tag),
    getElementById: () => null, querySelector: () => null, querySelectorAll: () => [],
    body: new Element('body'), addEventListener() {}, removeEventListener() {},
  };
  const window = { confirm: () => false };
  vm.runInNewContext(brainSource, { characterName: () => 'Ghost', userName: () => 'Lan', window, document, navigator: {}, URL, URLSearchParams, Blob, TextEncoder });
  return { window, document, request };
}

test('Brain Home distinguishes a failed growth read from an empty or dated one', async () => {
  for (const [ok, summary, expected] of [
    [false, {}, '无法读取更新记录'],
    [true, {}, '暂无更新记录'],
    [true, { last_updated_at: '2026-01-02T03:04:05' }, '最后更新 2026-01-02 03:04:05'],
  ]) {
    const { window, document, request } = harness(async url => ({
      ok: !url.includes('/growth?') || ok,
      json: async () => url.endsWith('/overview') ? { counts: {} } : { summary, days: [] },
    }));
    const host = document.createElement('section');
    await window.veilBrain.renderPage('brain-home', host, request);
    const output = texts(host);
    assert.ok(output.includes(expected), output.join(' | '));
    assert.equal(output.includes('无法读取记忆增长数据'), !ok);
  }
});

test('Brain Cognition renders historical experience rows without retired provenance controls', async () => {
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
      recent_runs: [], totals: {},
    }) };
    return { ok: true, status: 200, json: async () => ({ items: [], summary: {}, days: [] }) };
  };
  const { window, request: req } = harness(request);
  const host = new Element('section');
  await window.veilBrain.renderPage('brain-cognition', host, req);
  const out = texts(host).join('\n');
  assert.match(out, /历史情境经验/);
  assert.match(out, /成功经验/);
  assert.match(out, /read the file first/);
  assert.doesNotMatch(out, /来源、演化与反馈|反馈账本|驳回|否决/);
});

test('Brain Recall keeps the current turn view without loading retired P7 cards', async () => {
  const requested = [];
  const request = async url => {
    requested.push(String(url));
    return { ok: true, status: 200, json: async () => ({
      items: [{ request_id: 'req-current', summary: '真实召回标题', model: 'fictional-current-model' }],
      total: 1, page: 1, limit: 20, trends: [],
    }) };
  };
  const { window, request: req } = harness(request);
  const host = new Element('section');
  await window.veilBrain.renderPage('brain-recall', host, req);
  assert.ok(requested.some(url => url.includes('/api/brain/recall-turns')));
  assert.ok(!requested.some(url => url.includes('/api/brain/p7-recall')));
  const out = texts(host).join('\n');
  assert.match(out, /真实召回标题/);
  assert.match(out, /fictional-current-model/);
  assert.doesNotMatch(out, /P7 召回与注入诊断/);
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
  assert.match(out, /运行期召回、整理与注入异常统计/);
  assert.doesNotMatch(out, /P7-2/);
});

test('Brain Health can run the first scan when no report exists yet', async () => {
  const settings = { enabled: true, schedule: 'daily_night' };
  const request = async url => ({
    ok: true, status: 200, json: async () => String(url).endsWith('/scan')
      ? { report: { summary: { status_label: '首份巡检已完成' }, checks: [] } }
      : { report: null, settings },
  });
  const { window } = harness(request);
  const host = new Element('section');
  await window.veilBrain.renderPage('brain-health', host, request);
  const findButton = (node, label) => node.tag === 'button' && node.textContent === label
    ? node : node.children.map(child => findButton(child, label)).find(Boolean);
  assert.match(texts(host).join('\n'), /尚未运行检查/);
  const scan = findButton(host, '立即全面检查');
  assert.ok(scan, 'empty report must not hide the first-scan action');
  await scan.listeners.click();
  assert.match(texts(host).join('\n'), /首份巡检已完成/);
  assert.ok(findButton(host, '保存巡检设置'), 'scan response must not discard live scheduling settings');
});
