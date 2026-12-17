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

function setup(payload) {
  const document = { createElement: tag => new Element(tag), getElementById: () => null };
  const host = new Element('section');
  const requests = [];
  const bodies = [];
  const request = async (url, options) => {
    requests.push([url, options]);
    if (options?.method === 'POST') {
      bodies.push(JSON.parse(options.body));
      return { ok: true, json: async () => ({ ok: true }) };
    }
    return { ok: true, json: async () => payload };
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
    pending_cny: '0', ledger_unverified: false, categories: [], model_summary: 'fixture',
  };
}

test('budget form edits the base limit, not the effective limit with today\'s raise', async () => {
  const view = setup(budgetPayload('10', '25', '11', '26'));
  await view.render();
  const inputs = view.descendants('input');
  assert.deepEqual(inputs.slice(0, 2).map(input => input.value), ['10', '25']);
  assert.deepEqual(inputs.slice(0, 2).map(input => [input.min, input.step]), [['0.01', 'any'], ['0.01', 'any']]);
  const kpiText = view.descendants('div').map(node => node.textContent).join(' ');
  assert.match(kpiText, /上限 ¥11/);
});
test('saving limits posts only limits and keeps a working form', async () => {
  const view = setup(budgetPayload('10', '25', '11', '26'));
  await view.render();
  const inputs = view.descendants('input');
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
  inputs.at(-4).value = '3';
  inputs.at(-2).value = '0.75';
  await forms[2].listeners.submit({ preventDefault() {} });
  inputs.at(-1).value = '0.8';
  await forms[3].listeners.submit({ preventDefault() {} });
  assert.deepEqual(view.requests.filter(([, options]) => options?.method === 'POST').map(([url]) => url),
    ['/api/budget/category', '/api/experience-memory']);
  assert.deepEqual(view.bodies[0], { limits: { autonomy: '3', glance: '0.75' } });
  assert.deepEqual(view.bodies[1], { daily_budget_cny: '0.8' });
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
      cached_tokens: 400, cache_reported_calls: 1, cache_unknown_calls: 1, estimated_calls: 0, estimated_tokens: 0,
    },
    {
      date: '2026-11-25', category: 'autonomy', model: 'm-auto', calls: 1, pending_calls: 0,
      spent_cny: '0.05', pending_cny: '0', prompt_tokens: 300, completion_tokens: 80,
      cached_tokens: 0, cache_reported_calls: 0, cache_unknown_calls: 1, estimated_calls: 0, estimated_tokens: 0,
    },
  ];
  const view = setup(payload);
  await view.render();
  const selects = view.descendants('select');
  assert.equal(selects.length, 3);
  assert.equal(selects[0].value, '2026-11-26');
  const smallText = () => view.descendants('small').map(n => n.textContent).join(' ');
  assert.match(smallText(), /匹配 1 组/);
  assert.match(smallText(), /1 次未知/);

  selects[0].value = '';
  await selects[0].listeners.change();
  assert.match(smallText(), /匹配 2 组/);

  selects[1].value = 'autonomy';
  await selects[1].listeners.change();
  assert.match(smallText(), /匹配 1 组/);
});

test('formats 0E-8 and scientific notation cleanly and saves limits in the budget page', async () => {
  const payload = budgetPayload('10', '25', '10', '25');
  payload.daily.spent_cny = '0E-8';
  payload.pending_cny = '0E-8';
  payload.categories = [{ id: 'autonomy', spent_cny: '0E-8', pending_cny: '5E-7', limit_cny: '2' }];

  let posted = null;
  const document = { createElement: tag => new Element(tag), getElementById: () => null };
  const host = new Element('section');
  const request = async (url, options) => {
    if (options?.method === 'POST') {
      posted = JSON.parse(options.body);
      return { ok: true, json: async () => ({ ok: true, models: { limits: { daily_cny: '15', monthly_cny: '100' } } }) };
    }
    return { ok: true, json: async () => payload };
  };
  const window = { veilSettingHelp: (label, ...lines) => {
    const details = new Element('details');
    const summary = new Element('summary'); summary.textContent = label;
    details.append(summary, ...lines.map(line => { const p = new Element('p'); p.textContent = line; return p; }));
    return details;
  } };
  vm.runInNewContext(script, { window, document });
  await window.renderWorkspaceBudget(host, request);

  const descendants = (node, tag) => [...(node.tag === tag ? [node] : []), ...node.children.flatMap(child => descendants(child, tag))];
  const allText = descendants(host, 'div').concat(descendants(host, 'small'), descendants(host, 'span')).map(n => n.textContent).join(' ');
  assert.doesNotMatch(allText, /0E-8|5E-7/i);
  assert.match(allText, /¥0\b/);
  assert.match(allText, /¥0\.0000005/);

  const inputs = descendants(host, 'input');
  inputs[0].value = '15';
  inputs[1].value = '100';
  await descendants(host, 'form')[0].listeners.submit({ preventDefault() {} });
  assert.deepEqual(posted, { limits: { daily_cny: '15', monthly_cny: '100' } });
});
