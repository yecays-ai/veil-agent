'use strict';
const test = require('node:test');
const assert = require('node:assert/strict');
const { readFileSync } = require('node:fs');
const vm = require('node:vm');
const path = require('node:path');
const script = ['chat-inspection.js','workspace-budget.js'].map(file => readFileSync(path.join(__dirname, '..', file), 'utf8')).join('\n');

class Element {
  constructor(tag) {
    this.tag = tag;
    this.children = [];
    this.style = {};
    this.dataset = {};
    this.listeners = {};
    this.value = '';
    this.textContent = '';
    this.className = '';
    this.disabled = false;
  }
  append(...children) { this.children.push(...children); }
  replaceChildren(...children) { this.children = children; }
  setAttribute(name, value) { this[name] = value; }
  addEventListener(name, fn) { this.listeners[name] = fn; }
}

function setup(payload, read = () => ({ ok: true, data: payload })) {
  const document = { createElement: tag => new Element(tag), getElementById: () => null };
  const host = new Element('section');
  const requests = [];
  const bodies = [];
  const request = async (url, options) => {
    requests.push([url, options]);
    if (options) {
      bodies.push(structuredClone(options));
      return { ok: true, data: { ok: true } };
    }
    return read();
  };
  const window = { veilSettingHelp: (label, ...lines) => {
    const details = new Element('details');
    const summary = new Element('summary'); summary.textContent = label;
    details.append(summary, ...lines.map(line => { const p = new Element('p'); p.textContent = line; return p; }));
    return details;
  } };
  vm.runInNewContext(script, { window, document });
  const descendants = (node, tag) => [...(node.tag === tag ? [node] : []), ...node.children.flatMap(child => descendants(child, tag))];
  return { host, requests, bodies, window, render: () => window.renderWorkspaceBudget(host, request), descendants: tag => descendants(host, tag) };
}

function budgetPayload(dailyBase, monthlyBase, dailyLimit, monthlyLimit) {
  return {
    schema_version: 1, day: '2026-11-26', month: '2026-11',
    daily: { spent_cny: '1.25', limit_cny: dailyLimit, base_limit_cny: dailyBase, remaining_cny: '9.25' },
    monthly: { spent_cny: '1.25', limit_cny: monthlyLimit, base_limit_cny: monthlyBase, remaining_cny: '24.25' },
    pending_cny: '0', ledger_unverified: false, categories: [],
  };
}

test('budget form saves base limits without writing today\'s raise', async () => {
  const view = setup(budgetPayload('10', '25', '11', '26'));
  await view.render();
  const inputs = view.descendants('input');
  assert.deepEqual(inputs.slice(0, 2).map(input => input.value), ['10', '25']);
  assert.deepEqual(inputs.slice(0, 2).map(input => [input.min, input.step]), [['0.01', 'any'], ['0.01', 'any']]);
  const kpiText = view.descendants('div').map(node => node.textContent).join(' ');
  assert.match(kpiText, /上限 ¥11/);
  inputs[0].value = '1.5';
  inputs[1].value = '26.5';
  const form = view.descendants('form')[0];
  await form.listeners.submit({ preventDefault() {} });
  assert.deepEqual(view.bodies[0], { limits: { daily_cny: '1.5', monthly_cny: '26.5' } });
  assert.match(view.descendants('small').map(node => node.textContent).join(' '), /已保存/);
  assert.equal(view.descendants('button')[1].disabled, false);
});

test('category and experience budgets save through existing endpoints', async () => {
  const payload = budgetPayload('10', '25', '10', '25');
  payload.categories = [{ id: 'autonomy', spent_cny: '0', pending_cny: '0', limit_cny: '2' },
    { id: 'glance', spent_cny: '0', pending_cny: '0', limit_cny: '1' }];
  payload.autonomy_limits = { next_run_budget_cny: '0.416667', remaining_runs: 12, daily_max_runs: 12, max_tool_steps: 60, glance_max_steps: 4 };
  payload.experience_memory = { daily_budget_cny: '0.5' };
  const view = setup(payload);
  await view.render();
  const auto = setup({...payload, autonomy_limits: {...payload.autonomy_limits, max_tool_steps: 0}});
  await auto.render();
  assert.match(auto.descendants('p').map(node => node.textContent).join(' '), /自主按预算运行/);
  const stale = setup({...payload, autonomy_limits: {...payload.autonomy_limits, wake_active: true}});
  await stale.render();
  const activeNote = stale.descendants('p').map(node => node.textContent).join(' ');
  assert.match(activeNote, /本次结束后更新/);
  assert.doesNotMatch(activeNote, /今日还可醒来 12 次/);
  const forms = view.descendants('form');
  const inputs = view.descendants('input');
  assert.equal(inputs.at(-1).value, '0.5');
  assert.match(view.descendants('p').map(node => node.textContent).join(' '), /剩余额度.*剩余次数/);
  assert.ok(view.descendants('label').every(node => !node.textContent.includes('单次醒来')));
  inputs[0].value = '12'; // Leave the daily limit draft open while saving a different form.
  inputs.at(-4).value = '3';
  inputs.at(-2).value = '0.75';
  await forms[2].listeners.submit({ preventDefault() {} });
  assert.equal(inputs[0].value, '12');
  inputs.at(-1).value = '0.8';
  await forms[3].listeners.submit({ preventDefault() {} });
  assert.deepEqual(view.requests.filter(([, options]) => options).map(([url]) => url),
    ['/api/budget/category', '/api/experience-memory']);
  assert.deepEqual(view.bodies[0], { limits: { autonomy: '3', glance: '0.75' } });
  assert.deepEqual(view.bodies[1], { daily_budget_cny: '0.8' });
  await forms[0].listeners.submit({ preventDefault() {} });
  assert.deepEqual(view.bodies[2], { limits: { daily_cny: '12', monthly_cny: '25' } });
  const staleForm = stale.descendants('form')[2];
  await staleForm.listeners.submit({ preventDefault() {} });
  assert.equal(stale.bodies.length, 0);
  stale.descendants('input').at(-3).value = '8';
  await staleForm.listeners.submit({ preventDefault() {} });
  assert.deepEqual(stale.bodies[0], { limits: { daily_max_runs: '8' } });
});

test('breakdown filters by date, module and model while distinguishing unknown cache', async () => {
  const payload = budgetPayload('10', '25', '10', '25');
  payload.breakdown = [
    {
      date: '2026-11-26', category: 'chat', model: 'm-chat', calls: 2, pending_calls: 0,
      spent_cny: '0.20', pending_cny: '0', prompt_tokens: 1000, completion_tokens: 200,
      cached_tokens: 400, cache_reported_input_tokens: 500, cache_route: 'aaabbbcccddd',
      cache_unknown_calls: 1, estimated_calls: 0, estimated_tokens: 0,
    },
    {
      date: '2026-11-25', category: 'autonomy', model: 'm-auto', calls: 1, pending_calls: 0,
      spent_cny: '0.05', pending_cny: '0', prompt_tokens: 300, completion_tokens: 80,
      cached_tokens: 0, cache_unknown_calls: 1, estimated_calls: 0, estimated_tokens: 0,
    },
  ];
  const view = setup(payload);
  await view.render();
  const details = view.descendants('details');
  assert.deepEqual(details.slice(0, 2).map(section => section.children[0].textContent),
    ['用量与缓存明细', '模块限额与频率']);
  assert.ok(details.every(section => !section.open));
  const selects = view.descendants('select');
  assert.equal(selects.length, 3);
  assert.equal(selects[0].value, '2026-11-26');
  const smallText = () => view.descendants('small').map(n => n.textContent).join(' ');
  assert.match(smallText(), /匹配 1 组/);
  assert.match(smallText(), /1 次未知/);
  assert.match(smallText(), /缓存命中 80%（400 \/ 500 已核实输入 tokens）/);
  assert.match(view.descendants('strong').map(n => n.textContent).join(' '), /线路 aaabbbcccddd/);

  selects[0].value = '';
  await selects[0].listeners.change();
  assert.match(smallText(), /匹配 2 组/);

  selects[1].value = 'autonomy';
  await selects[1].listeners.change();
  assert.match(smallText(), /匹配 1 组/);
  assert.match(smallText(), /缓存命中率暂无/);
  assert.doesNotMatch(smallText(), /缓存命中 0%/);
});

test('budget displays small and zero costs without scientific notation', async () => {
  const payload = budgetPayload('10', '25', '10', '25');
  payload.daily.spent_cny = '0E-8';
  payload.pending_cny = '0E-8';
  payload.categories = [{ id: 'autonomy', spent_cny: '0E-8', pending_cny: '5E-7', limit_cny: '2' }];

  const view = setup(payload);
  await view.render();
  const allText = ['div', 'small', 'span'].flatMap(tag => view.descendants(tag)).map(node => node.textContent).join(' ');
  assert.doesNotMatch(allText, /0E-8|5E-7/i);
  assert.match(allText, /¥0\b/);
  assert.match(allText, /¥0\.0000005/);
});

test('budget shows the cost of Dream and saves its settings revision', async () => {
  const view = setup({
    ...budgetPayload('10', '300', '10', '300'),
    categories: [{ id: 'cognitive_consolidation', spent_cny: '0.012', pending_cny: '0', limit_cny: null }],
    cognitive_consolidation: {
      enabled: false, daily_cap_cny: '0.05', spent_cny: '0.012', pending_cny: '0', remaining_cny: '0.038',
      interval_hours: 24, max_runs_per_day: 2, runs_today: 1, status_text: '已关闭（默认关闭）',
      cognition_written: 2, cognition_revised: 1, settings_revision: 5,
    },
  });
  await view.render();
  const out = ['h3', 'p', 'div', 'small'].flatMap(tag => view.descendants(tag)).map(node => node.textContent).join(' ');
  assert.match(out, /后台认知巩固 · 当前角色/);
  assert.match(out, /认知巩固/);
  assert.match(out, /今日已用 ¥0\.012/);

  const consForm = view.descendants('form')[1];
  const inputs = view.descendants('input').slice(2, 6);
  inputs[0].checked = true;
  inputs[1].value = '0.08';
  inputs[2].value = '12';
  inputs[3].value = '3';
  await consForm.listeners.submit({ preventDefault() {} });
  assert.deepEqual(view.requests.filter(([, options]) => options).map(([url]) => url), ['/api/brain/consolidation/settings']);
  assert.deepEqual(view.bodies[0], {
    values: { enabled: true, daily_budget_cny: 0.08, interval_hours: 12, max_runs_per_day: 3 },
    expected_revision: 5,
  });
});


test('returning to budget refreshes the mounted form without discarding its draft', async () => {
  const original = budgetPayload('10', '25', '11', '26');
  let get = 0, resolveOld;
  const view = setup(original, () => ++get === 2
    ? new Promise(resolve => { resolveOld = resolve; })
    : { ok: true, data: get === 1 ? original : budgetPayload('12.5', '25', '12.5', '25') });
  await view.render();
  const root = view.host.children[0], input = view.descendants('input')[0];
  input.value = '12.5';
  const old = view.render();
  assert.equal(view.host.children[0], root);
  assert.equal(input.value, '12.5');
  await view.descendants('form')[0].listeners.submit({ preventDefault() {} });
  resolveOld({ ok: true, data: original });
  await old;
  assert.equal(input.value, '12.5');
  assert.match(view.descendants('div').map(node => node.textContent).join(' '), /上限 ¥12.5/);
  await view.descendants('form')[0].listeners.submit({ preventDefault() {} });
  assert.equal(view.bodies.length, 1);
});
