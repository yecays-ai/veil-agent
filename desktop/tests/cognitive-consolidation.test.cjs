'use strict';
const { test } = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

const brainSource = ['chat-inspection.js', 'workspace-memory-editors.js', 'workspace-brain-diagnostics.js', 'workspace-brain.js']
  .map(file => fs.readFileSync(path.join(__dirname, '..', file), 'utf8')).join('\n');
const mainSource = fs.readFileSync(path.join(__dirname, '..', 'main.cjs'), 'utf8');

class Element {
  constructor(tag) {
    this.tag = tag;
    this.children = [];
    this.style = {};
    this.dataset = {};
    this.listeners = {};
    this.className = '';
    this.textContent = '';
    this.value = '';
    this.hidden = false;
    this.disabled = false;
    this.checked = false;
    this.type = '';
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
  contains(node) { return this === node || this.children.some(child => child instanceof Element && child.contains(node)); }
  focus() {}
}

function texts(node) {
  const own = node && node.textContent ? [String(node.textContent)] : [];
  return own.concat(...(node.children || []).map(texts));
}

function descendants(node, tag) {
  return [...(node.tag === tag ? [node] : []), ...(node.children || []).flatMap(c => descendants(c, tag))];
}

function brainView() {
  const document = {
    createElement: tag => new Element(tag),
    getElementById: () => null, querySelector: () => null, querySelectorAll: () => [],
    body: new Element('body'), addEventListener() {}, removeEventListener() {},
  };
  const window = { confirm: () => false, veilDesktop: {} };
  vm.runInNewContext(brainSource, { characterName: () => 'Ghost', userName: () => 'Lan', window, document, navigator: {}, URL, URLSearchParams, Blob, TextEncoder });
  return {window, host: new Element('section')};
}

const sampleConsolidation = {
  available: true,
  policy_version: 's6-3.v1',
  settings_revision: 3,
  persistence_path: 'peter/cognitive-consolidation.json',
  settings: {
    enabled: false, interval_hours: 24, max_runs_per_day: 2,
    daily_budget_cny: 0.05, timeout_seconds: 25,
  },
  effective: {
    code: 'disabled', status_text: '已关闭（默认关闭）',
    runs_today: 0, max_runs_per_day: 2, processed_memories: 14, processed_autonomy: 3,
    last_run_at: '2026-11-27T23:00:00+08:00', last_status: 'completed', last_reason: '',
  },
  budget: { day: '2026-11-28', daily_cap_cny: '0.05', spent_cny: '0.012', pending_cny: '0', remaining_cny: '0.038' },
  totals: { cognition_written: 2, cognition_revised: 1, cognition_blocked: 1, importance_proposed: 1 },
  experience_candidates: [{
    id: 'exp-abc123', kind: 'communication_pattern', status: 'uncertain',
    trigger_condition: '深夜疲惫表达低落时', guidance: '先安静陪伴，不急着长篇说教',
    reason: '两次夜间交流印证', evidence_refs: ['memory:m1', 'memory:m2'],
  }],
  recent_runs: [{
    run_id: 'cons-001', started_at: '2026-11-27T23:00:00+08:00', finished_at: '2026-11-27T23:00:04+08:00',
    status: 'completed', reason: '', cost_cny: 0.012,
    inputs: { new_memory_ids: ['m1', 'm2'], anchor_memory_ids: ['m0'], autonomy_ids: ['autonomy:2026-11-27T14:00:00+08:00'] },
    results: {
      cognition_updates: [{
        kind: 'revision', section: 'relationship',
        item_id: 'new-note', governance_outcome: 'accepted', evidence_refs: ['memory:m1', 'chat:u2'],
        effective_status: 'effective_confirmed',
      }],
      importance_proposals: [{
        memory_id: 'm1', memory_title: '周二加班晚归', current_importance: 5,
        proposed_importance: 6, outcome: 'pending_review', reason: '关系意义增强',
      }],
    },
  }],
};

test('Brain Home renders cognitive consolidation panel with default-off switch, frequency and cost controls', async () => {
  const {window, host} = brainView();
  const { status_text: _omitted, ...effective } = sampleConsolidation.effective;
  const urls = [];
  const request = async url => {
    urls.push(url);
    return {ok: true, json: async () => ({
      counts: { active: 2, pinned: 1, archived: 0, events_total: 1, events_pending_story: 0,
        events_pending_review: 0, week_added: 1, pending_vector: 0, tombstones: 0, week_updated: 1 },
      growth: {summary: {}, days: []}, health_summary: {}, layers: [], recall_association: null,
      consolidation: {...sampleConsolidation, effective},
    })};
  };
  window.veilDesktop.request = async (...args) => { const response = await request(...args); return {...response, data: await response.json()}; };  await window.veilBrain.renderPage('brain-home', host);
  assert.deepEqual(urls, ['/api/brain/overview']);
  const out = texts(host).join('\n');
  assert.match(out, /后台认知巩固（Dream）/);
  assert.match(out, /策略 s6-3\.v1/);
  assert.match(out, /已关闭（默认关闭）/);
  assert.match(out, /去预算页编辑巩固设置/);
  assert.match(out, /立即运行一次巩固/);
  // Manual run button stays enabled even when background consolidation is off.
  const runButton = descendants(host, 'button').find(b => b.textContent === '立即运行一次巩固');
  assert.equal(runButton.disabled, false);
});

test('Brain Cognition shows change evidence and the full historical experience list', async () => {
  const {window, host} = brainView();
  const experienceCandidates = Array.from({ length: 15 }, (_, idx) => ({
    id: `exp-${idx}`, kind: 'tool_lesson', status: idx === 14 ? 'uncertain' : 'confirmed',
    trigger_condition: `情境 ${idx}`, guidance: `经验条目编号_${idx}`,
    reason: '测试不截断', evidence_refs: ['memory:m1'],
  }));
  const urls = [];
  const request = async url => {
    urls.push(url);
    return {
      ok: true, status: 200, json: async () => ({
        versions: [], consolidation: {...sampleConsolidation,
          experience_candidates: [...sampleConsolidation.experience_candidates, ...experienceCandidates]},
        learned: {
          max_bytes: 6200,
          sections: { facts: { text: '' }, growth: { text: '' } },
          relationship: { items: [
            {id: 'old-note', status: 'outdated', text: '周末十点前别发消息', superseded_by: 'new-note'},
            {id: 'merged-note', status: 'outdated', text: '消息别连着发', superseded_by: 'new-note'},
            {id: 'unrelated', status: 'outdated', text: '不相关的旧文', superseded_by: 'another-note'},
            {id: 'new-note', status: 'confirmed', text: '周末九点后就可以发消息'},
          ] },
          ongoing: { items: [] },
        },
      }),
    };
  };
  window.veilDesktop.request = async (...args) => { const response = await request(...args); return {...response, data: await response.json()}; };  await window.veilBrain.renderPage('brain-cognition', host);
  assert.deepEqual(urls, ['/api/peter-page?view=cognition']);
  const out = texts(host).join('\n');
  assert.match(out, /后台认知巩固结果与演化记录/);
  assert.match(out, /修订认知 · relationship/);
  assert.match(out, /已生效（已确认）/);
  assert.match(out, /旧：周末十点前别发消息/);
  assert.match(out, /旧：周末十点前别发消息\n消息别连着发\n新：周末九点后就可以发消息/);
  assert.doesNotMatch(out, /旧：不相关的旧文/);
  assert.match(out, /memory:m1、chat:u2/);
  assert.doesNotMatch(out, /待审认知候选/);
  assert.match(out, /情境经验/);
  assert.match(out, /经验条目编号_0/);
  assert.match(out, /经验条目编号_14/);
  assert.ok(out.indexOf('经验条目编号_14') < out.indexOf('经验条目编号_0'));
  assert.match(out, /先安静陪伴，不急着长篇说教/);
});

test('Brain Cognition still opens through an older Electron route allowlist', async () => {
  const {window, host} = brainView();
  const urls = [];
  const request = async url => {
    urls.push(url);
    if (url.includes('?view=cognition')) return {ok: false, status: 403, json: async () => ({})};
    const data = url === '/api/peter-page' ? {learned: {sections: {facts: {text: 'Legacy fixture'}}}} : {};
    return {ok: true, status: 200, json: async () => data};
  };
  window.veilDesktop.request = async (...args) => { const response = await request(...args); return {...response, data: await response.json()}; };  await window.veilBrain.renderPage('brain-cognition', host);
  assert.deepEqual(urls, ['/api/peter-page?view=cognition', '/api/peter-page', '/api/peter-page/versions', '/api/brain/consolidation']);
  assert.match(texts(host).join('\n'), /Legacy fixture/);
});

test('Electron main.cjs allows active consolidation routes and rejects retired weights/experience routes', () => {
  const start = mainSource.indexOf('const MEMORY_POSTS =');
  const end = mainSource.indexOf("ipcMain.handle('chat:request'", start);
  const context = vm.createContext({ URL });
  const allowed = vm.runInContext(mainSource.slice(start, end) + '; allowedChatRequest', context);
  assert.equal(allowed('/api/brain/consolidation', 'GET'), true);
  assert.equal(allowed('/api/peter-page', 'GET', 'peter'), true);
  assert.equal(allowed('/api/peter-page?view=cognition', 'GET', 'peter'), false);
  assert.equal(allowed('/api/peter-page?view=cognition', 'GET', 'brain-cognition'), true);
  assert.equal(allowed('/api/peter-page?view=cognition&view=cognition', 'GET'), false);
  assert.equal(allowed('/api/brain/consolidation?limit=12', 'GET'), true);
  assert.equal(allowed('/api/brain/consolidation?evil=1', 'GET'), false);
  assert.equal(allowed('/api/brain/consolidation/settings', 'POST'), true);
  assert.equal(allowed('/api/brain/consolidation/run', 'POST'), true);
  assert.equal(allowed('/api/brain/experience-injection', 'POST'), false);
  assert.equal(allowed('/api/brain/consolidation/experience', 'POST'), false);
  assert.equal(allowed('/api/brain/consolidation/cognition', 'POST'), false);
  assert.equal(allowed('/api/brain/memory-weights', 'GET'), false);
  assert.equal(allowed('/api/brain/memory-weights', 'POST'), false);
  assert.equal(allowed('/api/config/inventory', 'GET'), false);
});

test('facts and growth edit where they are displayed and keep a rejected draft', async () => {
  const {window, host} = brainView();
  const sections = { facts: { text: 'Existing fact', updated_at: 'v1' },
    growth: { text: 'Existing growth', updated_at: 'v2' } };
  const posts = [];
  const request = async (url, options) => {
    if (url === '/api/peter-page' && options) {
      const body = options;
      posts.push(structuredClone(body));
      if (body.section === 'facts') return { ok: false, json: async () => ({ error: '另一窗口又改过' }) };
      sections.growth = { text: body.text, updated_at: 'v3' };
    }
    return { ok: true, json: async () => url === '/api/peter-page?view=cognition' ?
      { learned: { available: true, sections, relationship: { items: [] }, ongoing: { items: [] } },
        versions: [], consolidation: null } : {} };
  };
  window.veilDesktop.request = async (...args) => { const response = await request(...args); return {...response, data: await response.json()}; };  await window.veilBrain.renderPage('brain-cognition', host);
  const edit = descendants(host, 'button').filter(b => b.textContent === '编辑');
  assert.equal(edit.length, 2);
  edit.forEach(b => b.listeners.click());
  const [facts, growth] = descendants(host, 'textarea');
  facts.value = 'Unsubmitted fact'; facts.listeners.input();
  growth.value = 'Edited growth'; growth.listeners.input();
  const save = descendants(host, 'button').filter(b => b.textContent === '保存');
  await save[0].listeners.click();
  assert.match(texts(host).join('\n'), /另一窗口又改过/);
  assert.equal(facts.value, 'Unsubmitted fact');
  await save[1].listeners.click();
  assert.equal(descendants(host, 'textarea')[0].value, 'Unsubmitted fact');
  assert.match(texts(host).join('\n'), /Edited growth/);
  assert.deepEqual(posts, [
    { action: 'save_learned', section: 'facts', text: 'Unsubmitted fact', expected_updated_at: 'v1' },
    { action: 'save_learned', section: 'growth', text: 'Edited growth', expected_updated_at: 'v2' },
  ]);
});

test('Brain Home distinguishes a failed growth read from an empty or dated one', async () => {
  for (const [ok, summary, expected] of [
    [false, {}, '无法读取更新记录'],
    [true, {}, '暂无更新记录'],
    [true, { last_updated_at: '2026-01-02T03:04:05' }, '最后更新 2026-01-02 03:04:05'],
  ]) {
    const {window, host} = brainView();
    const urls = [];
    const request = async url => {
      urls.push(url);
      return {ok: true, json: async () => ({counts: {}, growth: ok ? {summary, days: []} : null})};
    };
    window.veilDesktop.request = async (...args) => { const response = await request(...args); return {...response, data: await response.json()}; };    await window.veilBrain.renderPage('brain-home', host);
    assert.deepEqual(urls, ['/api/brain/overview']);
    const output = texts(host);
    assert.ok(output.includes(expected), output.join(' | '));
    assert.equal(output.includes('无法读取记忆增长数据'), !ok);
  }
});

test('Brain Recall shows the selected turn and its model', async () => {
  const requested = [];
  const request = async url => {
    requested.push(String(url));
    return { ok: true, status: 200, json: async () => ({
      items: [{ request_id: 'req-current', summary: '真实召回标题', model: 'fictional-current-model' }],
      total: 1, page: 1, limit: 20, trends: [],
    }) };
  };
  const {window, host} = brainView();
  window.veilDesktop.request = async (...args) => { const response = await request(...args); return {...response, data: await response.json()}; };  await window.veilBrain.renderPage('brain-recall', host);
  assert.ok(requested.some(url => url.includes('/api/brain/recall-turns')));
  const out = texts(host).join('\n');
  assert.match(out, /真实召回标题/);
  assert.match(out, /fictional-current-model/);
  await window.veilBrain.renderPage('brain-recall', host, 'missing-turn');
  assert.match(texts(host).join(' '), /目标召回不在当前列表/);
});

test('Brain Health can run the first scan when no report exists yet', async () => {
  const settings = { enabled: true, schedule: 'daily_night' };
  const request = async url => ({
    ok: true, status: 200, json: async () => String(url).endsWith('/scan')
      ? { report: { summary: { status_label: '首份巡检已完成' }, checks: [{ id: 'H-8', title: '运行期召回', severity: 'warn' }] } }
      : { report: null, settings },
  });
  const {window, host} = brainView();
  window.veilDesktop.request = async (...args) => { const response = await request(...args); return {...response, data: await response.json()}; };  await window.veilBrain.renderPage('brain-health', host);
  const findButton = label => descendants(host, 'button').find(button => button.textContent === label);
  assert.match(texts(host).join('\n'), /尚未运行检查/);
  const scan = findButton('立即全面检查');
  assert.ok(scan, 'empty report must not hide the first-scan action');
  await scan.listeners.click();
  assert.match(texts(host).join('\n'), /首份巡检已完成/);
  assert.match(texts(host).join('\n'), /运行期召回/);
  assert.ok(findButton('保存巡检设置'), 'scan response must not discard live scheduling settings');
});

async function renderHealthPeriod(report, periodLines) {
  const {window, host} = brainView();
  const request = async (url) => ({
    ok: true, status: 200, json: async () => String(url).includes('/api/brain/health')
      ? { report, period_lines: periodLines, settings: { enabled: true, schedule: 'daily_night', idle_only: true } }
      : {},
  });
  window.veilDesktop.request = async (...args) => { const response = await request(...args); return {...response, data: await response.json()}; };  await window.veilBrain.renderPage('brain-health', host);
  return texts(host).join('\n');
}

test('incomplete period card is inserted and does not show unchecked zeros', async () => {
  const text = await renderHealthPeriod({
    summary: { status: 'incomplete', status_label: '本轮未完成', total_checks: 1, good_count: 0, warn_count: 1, error_count: 0 },
    checks: [], from_date: '2026-11-01', to_date: '2026-11-20', scope: { label: '全库当前 + 指定期间' },
    period: {
      requested: true, status: 'incomplete',
      growth: { memories_created: 0, events_created: 0, event_stages: 0, versions: 0, learned_context_changes: 0 },
      duplicates: { count: 0, evidences: [] }, fragments: { count: 0, evidences: [] },
      dangling: { count: 0, evidences: [] }, index_anomalies: { count: 0, evidences: [] },
      historical_state: { available: false, reason: 'no_snapshot_in_range' },
    },
  }, ['- 指定期间检查未完成，计数未统计。', '- 历史快照：本轮未完成，不判断有没有快照。']);
  assert.match(text, /指定期间变化与异常/);
  assert.match(text, /未完成/);
  assert.match(text, /未统计/);
  assert.doesNotMatch(text, /期间新增：记忆 0/);
  assert.doesNotMatch(text, /没有巡检历史快照/);
});

test('one complete snapshot is unknown, not a verified zero change', async () => {
  const text = await renderHealthPeriod({
    summary: { status: 'good', status_label: '状态正常', total_checks: 1, good_count: 1, warn_count: 0, error_count: 0 },
    checks: [], from_date: '2026-11-01', to_date: '2026-11-20', scope: { label: '全库当前 + 指定期间' },
    period: {
      requested: true, status: 'available',
      growth: { memories_created: 2, events_created: 1, event_stages: 0, versions: 0, learned_context_changes: 0 },
      duplicates: { count: 0, evidences: [] }, fragments: { count: 0, evidences: [] },
      dangling: { count: 0, evidences: [] }, index_anomalies: { count: 0, evidences: [] },
      historical_state: {
        available: true, delta_known: false, observations: 1, reason: 'single_complete_snapshot',
        delta: { active_memories: null, events_total: null },
        limit: '只有一条完整快照，没有第二个观测值，变化未知，不能写成 0。',
      },
    },
  }, ['- 期间新增记忆：2 条', '- 历史快照：1 次完整记录，变化未知。']);
  assert.match(text, /指定期间变化与异常/);
  assert.match(text, /期间新增记忆：2/);
  assert.match(text, /变化未知/);
  assert.doesNotMatch(text, /活跃记忆变化 0/);
  assert.doesNotMatch(text, /没有巡检历史快照/);
});
