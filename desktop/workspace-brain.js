(() => {
  'use strict';

  const BRAIN_PAGES = new Set([
    'brain-home',
    'workspace-events',
    'brain-cognition',
    'brain-recall',
    'brain-health',
  ]);

  let healthWarnFlag = false;
  let memoryAddonMounted = false;
  let lastReq = (url, opt) => fetch(url, opt);

  function el(tag, className, text) {
    const node = document.createElement(tag);
    if (className) node.className = className;
    if (text !== undefined && text !== null) node.textContent = String(text);
    return node;
  }

  function pill(text, tone = '') {
    return el('span', tone ? `veil-pill ${tone}` : 'veil-pill', text);
  }

  function btn(text, variant = '') {
    const b = el('button', variant ? `veil-btn ${variant}` : 'veil-btn', text);
    b.type = 'button';
    return b;
  }

  const MEMORY_TYPE_LABELS = {
    preference: '偏好习惯',
    fact: '事实记忆',
    experience: '经历故事',
    event: '共同事件',
    todo: '待办约定',
    reflection: '成长反思',
    relationship: '关系认知',
    memory: '日常记忆',
  };

  function labelMemoryType(key) {
    return MEMORY_TYPE_LABELS[String(key || '').toLowerCase()] || String(key || '其他');
  }

  async function copyText(text) {
    const str = String(text || '');
    if (navigator.clipboard && typeof navigator.clipboard.writeText === 'function') {
      try {
        await navigator.clipboard.writeText(str);
        return true;
      } catch {
        // fallback below
      }
    }
    try {
      const ta = document.createElement('textarea');
      ta.value = str;
      ta.style.position = 'fixed';
      ta.style.opacity = '0';
      document.body.appendChild(ta);
      ta.select();
      const ok = document.execCommand('copy');
      ta.remove();
      return ok;
    } catch {
      return false;
    }
  }

  function formatTime(iso) {
    if (!iso) return '—';
    return String(iso).replace('T', ' ').slice(0, 19);
  }

  function shortSha(sha) {
    return sha ? String(sha).slice(0, 8) : '—';
  }

  async function reqJson(req, url, options) {
    // A dropped connection must surface as a failed request, not as an unhandled rejection that
    // leaves a just-disabled control impossible to retry. Write requests are never auto-retried:
    // the server may already have committed.
    try {
      const res = await req(url, options);
      let data = null;
      try {
        data = await res.json();
      } catch {
        data = null;
      }
      return { ok: res.ok, status: res.status, data };
    } catch (err) {
      return { ok: false, status: 0, data: null, error: err };
    }
  }

  function buildLineDiffNode(diffLines) {
    const box = el('div', 'diff-box');
    if (!Array.isArray(diffLines) || !diffLines.length) {
      box.textContent = '（内容无文本差异）';
      return box;
    }
    for (const line of diffLines) {
      const span = el('div', '', line);
      if (line.startsWith('+') && !line.startsWith('+++')) span.className = 'diff-add';
      else if (line.startsWith('-') && !line.startsWith('---')) span.className = 'diff-del';
      box.append(span);
    }
    return box;
  }

  function buildReadableDiffNode(diffLines, oldText = '', newText = '') {
    const wrap = el('div', 'stack-sm');
    let beforeLines = [];
    let afterLines = [];
    if (Array.isArray(diffLines) && diffLines.length) {
      for (const ln of diffLines) {
        if (ln.startsWith('---') || ln.startsWith('+++') || ln.startsWith('@@')) continue;
        if (ln.startsWith('-')) beforeLines.push(ln.slice(1).trimStart());
        else if (ln.startsWith('+')) afterLines.push(ln.slice(1).trimStart());
        else {
          const clean = ln.startsWith(' ') ? ln.slice(1) : ln;
          beforeLines.push(clean);
          afterLines.push(clean);
        }
      }
    }
    const beforeStr = beforeLines.join('\n').trim() || String(oldText || '').trim();
    const afterStr = afterLines.join('\n').trim() || String(newText || '').trim();

    if (beforeStr || afterStr) {
      const grid = el('div', 'diff-compare-grid');
      const colB = el('div', 'diff-compare-col before');
      colB.append(el('span', 'diff-compare-label', '修改前'), document.createTextNode(beforeStr || '（新增内容，此前无记录）'));
      const colA = el('div', 'diff-compare-col after');
      colA.append(el('span', 'diff-compare-label', '修改后'), document.createTextNode(afterStr || '（已清空或移除）'));
      grid.append(colB, colA);
      wrap.append(grid);
    }
    if (Array.isArray(diffLines) && diffLines.length) {
      const rawDet = el('details', 'tech-evidence');
      rawDet.append(el('summary', '', '查看原始行级 Diff'), buildLineDiffNode(diffLines));
      wrap.append(rawDet);
    }
    return wrap;
  }

  function openBrainModal(title, subtitle, buildContent) {
    const existing = document.getElementById('veil-brain-modal');
    if (existing) existing.remove();

    const backdrop = el('div', 'veil-modal-backdrop');
    backdrop.id = 'veil-brain-modal';
    const card = el('div', 'veil-modal-card wide');
    card.setAttribute('role', 'dialog');
    card.setAttribute('aria-modal', 'true');

    const head = el('div', 'veil-modal-head');
    const titleBox = el('div');
    titleBox.append(el('h3', '', title));
    if (subtitle) titleBox.append(el('small', 'muted', subtitle));
    const closeBtn = btn('关闭', 'sm');
    const closeModal = () => {
      backdrop.remove();
      document.removeEventListener('keydown', onKey);
    };
    const onKey = e => { if (e.key === 'Escape') closeModal(); };
    closeBtn.addEventListener('click', closeModal);
    backdrop.addEventListener('click', e => { if (e.target === backdrop) closeModal(); });
    document.addEventListener('keydown', onKey);

    head.append(titleBox, closeBtn);
    const body = el('div', 'stack-sm');
    buildContent(body, closeModal);
    card.append(head, body);
    backdrop.append(card);
    document.body.append(backdrop);
    return closeModal;
  }

  function renderEmptyState(title, subtitle) {
    const box = el('div', 'empty-pane');
    box.append(el('span', 'empty-pane-mark'), el('strong', '', title), el('small', '', subtitle));
    return box;
  }

  function memorySwitchRow(label, checked, detail, onChange) {
    const item = el('div', 'layer-item');
    const top = el('div', 'layer-item-top');
    top.append(el('strong', '', label));
    const sw = el('button', 'workspace-switch');
    sw.type = 'button';
    sw.setAttribute('role', 'switch');
    sw.setAttribute('aria-checked', String(Boolean(checked)));
    sw.setAttribute('aria-label', label + '开关');
    sw.title = checked ? '点击关闭' : '点击启用';
    sw.addEventListener('click', () => {
      const next = !Boolean(checked);
      checked = next;
      sw.setAttribute('aria-checked', String(next));
      onChange(next);
    });
    top.append(sw);
    item.append(top);
    if (detail) item.append(el('small', '', detail));
    return item;
  }

  function memoryNumberRow(label, value, options, onChange) {
    const item = el('div', 'layer-item');
    item.append(el('strong', '', label));
    const input = el('input', 'veil-input');
    input.type = 'number';
    input.value = String(value);
    if (options.min !== undefined) input.min = String(options.min);
    if (options.max !== undefined) input.max = String(options.max);
    if (options.step !== undefined) input.step = String(options.step);
    input.style.maxWidth = '140px';
    input.addEventListener('change', () => {
      const num = Number(input.value);
      if (!Number.isFinite(num)) {
        input.value = String(value);
        return;
      }
      value = num;
      onChange(num);
    });
    item.append(input);
    if (options.detail) item.append(el('small', '', options.detail));
    return item;
  }

  // P6-S6-1: the experimental switches and parameters live in this panel and are persisted in
  // data/<role>/memory-weights.json. The note states the hard guards so the UI never implies that
  // a toggle can weaken them.
  function buildMemoryWeightsPanel(req, host, data) {
    const draft = { ...(data.settings || {}) };
    const sub = el('div', 'veil-subpanel');
    sub.style.marginTop = '10px';
    const head = el('div', 'veil-card-head');
    const counters = data.counters || {};
    head.append(
      el('strong', '', '记忆权重与保护性衰减'),
      pill('策略 ' + (data.policy_version || 's6-1'), ''),
      pill('已跟踪 ' + (counters.tracked_memories || 0) + ' 条', ''),
    );
    const grid = el('div', 'six-layer-grid');
    grid.style.gridTemplateColumns = 'repeat(auto-fit, minmax(240px, 1fr))';
    grid.append(
      memorySwitchRow('送达后激活', draft.activation_enabled === true,
        '只有真正送达你的回复才更新 last_active 与强化次数；取消、失败、重启不写入。',
        v => { draft.activation_enabled = v; }),
      memorySwitchRow('保护性衰减', draft.decay_enabled === true,
        '只降低 importance<=6 且未置顶记忆的活跃度；importance>=7 与置顶永不衰减，衰减不删除、不隐藏。',
        v => { draft.decay_enabled = v; }),
      memorySwitchRow('活跃度参与排序（实验）', draft.ranking_enabled === true,
        '#455 的 AB-R5b 证据不足，默认关闭；打开后只加在检索分数上，不改重要度。',
        v => { draft.ranking_enabled = v; }),
      memorySwitchRow('自动应用安全增量', draft.reeval_auto_apply === true,
        '手动发起重评后，符合条件的提升最多到 ' + (draft.reeval_max_auto_importance || 7) + '；降权、置顶、锁定与重要记忆仍需确认。',
        v => { draft.reeval_auto_apply = v; }),
    );
    grid.append(
      memoryNumberRow('衰减半衰期（天）', draft.decay_half_life_days, {
        min: 7, max: 365, step: 1, detail: '越大，低重要度记忆的活跃度消退越慢。',
      }, v => { draft.decay_half_life_days = v; }),
      memoryNumberRow('活跃度排序权重', draft.ranking_weight, {
        min: 0, max: 0.2, step: 0.01,
        detail: '现网 importance 静态加分上限为 0.05；默认 0.05，排序开关关闭时不生效。',
      }, v => { draft.ranking_weight = v; }),
      memoryNumberRow('自动上限重要度', draft.reeval_max_auto_importance, {
        min: 5, max: 7, step: 1, detail: '自动提升不会越过这个值，硬上限 7；更高区间需要你确认。',
      }, v => { draft.reeval_max_auto_importance = v; }),
    );
    const actions = el('div', 'workspace-links');
    const saveBtn = btn('保存并下一轮生效', 'sm primary');
    const proposalsBtn = btn('重评建议（' + (counters.proposals_pending || 0) + '）', 'sm');
    const statusLine = el('small', 'muted', '');
    saveBtn.addEventListener('click', async () => {
      saveBtn.disabled = true;
      statusLine.textContent = '正在校验并持久化…';
      const res = await reqJson(req, '/api/brain/memory-weights', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ values: draft }),
      });
      saveBtn.disabled = false;
      if (!res.ok || !res.data?.ok) {
        statusLine.textContent = res.data?.error || '保存失败，已保留原设置。';
        return;
      }
      const rejected = res.data.rejected || {};
      if (Object.keys(rejected).length) {
        statusLine.textContent = '已保存；被拒绝的参数：' + Object.keys(rejected).join('、');
      } else {
        statusLine.textContent = '已保存到 ' + (res.data.persistence_path || '本机数据目录') + '，下一轮生效。';
      }
      if (typeof renderBrainHome === 'function') renderBrainHome(host, req);
    });
    proposalsBtn.addEventListener('click', () => openMemoryProposals(req, '', () => renderBrainHome(host, req)));
    actions.append(saveBtn, proposalsBtn);
    sub.append(head, grid, actions, statusLine);
    return sub;
  }

  function buildConsolidationPanel(req, host, data) {
    const initial = { ...(data.settings || {}) };
    const draft = { ...initial };
    const dirty = {};
    const expectedRevision = typeof data.settings_revision === 'number' ? data.settings_revision : null;
    const eff = data.effective || {};
    const budget = data.budget || {};
    const totals = data.totals || {};
    const p7 = data.p7_interface || {};
    const p7Counts = p7.counts || {};
    const sub = el('div', 'veil-subpanel');
    sub.style.marginTop = '10px';
    const head = el('div', 'veil-card-head');
    const tone = eff.code === 'active' ? 'good' : (eff.code === 'budget_exhausted' || eff.code === 'paused_budget_zero' ? 'warn' : '');
    head.append(
      el('strong', '', '后台认知巩固与经验提炼（灰度）'),
      pill('策略 ' + (data.policy_version || 's6-3.v1'), ''),
      pill(eff.status_text || (draft.enabled ? '已启用' : '已关闭（默认灰度关闭）'), tone),
    );
    const mark = (key, value) => {
      draft[key] = value;
      dirty[key] = value;
    };
    const grid = el('div', 'six-layer-grid');
    grid.style.gridTemplateColumns = 'repeat(auto-fit, minmax(240px, 1fr))';
    grid.append(
      memorySwitchRow('启用后台认知巩固', draft.enabled === true,
        '默认关闭供灰度体验；生成认知更新与经验候选，保留锁定/否决和独立费用上限。',
        v => mark('enabled', v)),
      memoryNumberRow('执行间隔（小时）', draft.interval_hours ?? 24, {
        min: 1, max: 168, step: 1, detail: '两次定时巩固之间的最小间隔，支持增量处理与跨日连续。',
      }, v => mark('interval_hours', v)),
      memoryNumberRow('每日最多次数', draft.max_runs_per_day ?? 2, {
        min: 1, max: 12, step: 1, detail: '防止无限循环与重复费用。',
      }, v => mark('max_runs_per_day', v)),
      memoryNumberRow('每日费用上限（¥）', draft.daily_budget_cny ?? 0.05, {
        min: 0, max: 5, step: 0.01, detail: '独立日预算硬上限（对照 AB-E1 约 ¥0.03/夜）；填 0 暂停付费运行。',
      }, v => mark('daily_budget_cny', v)),
      memoryNumberRow('单次超时（秒）', draft.timeout_seconds ?? 25, {
        min: 5, max: 120, step: 1, detail: '后台单次巩固模型请求超时，不阻塞正常聊天。',
      }, v => mark('timeout_seconds', v)),
    );
    const summaryLine = el('small', 'muted',
      `今日费用 ¥${budget.spent_cny ?? '0'} / 上限 ¥${budget.daily_cap_cny ?? draft.daily_budget_cny ?? '0.05'}（余额 ¥${budget.remaining_cny ?? '0'}） · `
      + `今日运行 ${eff.runs_today ?? 0}/${eff.max_runs_per_day ?? draft.max_runs_per_day ?? 2} 次 · `
      + `已处理记忆 ${eff.processed_memories ?? 0} 条 / 自主经历 ${eff.processed_autonomy ?? 0} 条 · `
      + `认知新增 ${totals.cognition_written ?? 0} / 修订 ${totals.cognition_revised ?? 0} / 拦截 ${totals.cognition_blocked ?? 0} · `
      + `P7 经验候选 ${p7Counts.total ?? 0} 条`);
    const actions = el('div', 'workspace-links');
    const saveBtn = btn('保存巩固设置', 'sm primary');
    const runBtn = btn('立即运行一次巩固', 'sm');
    if (initial.enabled !== true) {
      runBtn.disabled = true;
      runBtn.title = '请先开启「启用后台认知巩固」并保存后再手动运行';
    }
    const viewBtn = btn('查看巩固结果与演化', 'sm');
    const statusLine = el('small', 'muted', '');
    saveBtn.addEventListener('click', async () => {
      if (!Object.keys(dirty).length) {
        statusLine.textContent = '配置未改动。';
        return;
      }
      saveBtn.disabled = true;
      statusLine.textContent = '正在保存并持久化巩固配置…';
      const payload = { values: { ...dirty } };
      if (expectedRevision !== null) payload.expected_revision = expectedRevision;
      const res = await reqJson(req, '/api/brain/consolidation/settings', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(payload),
      });
      saveBtn.disabled = false;
      if (!res.ok || !res.data?.ok) {
        statusLine.textContent = res.data?.error || '保存失败，已保留原设置。';
        if (res.status === 409 && typeof renderBrainHome === 'function') renderBrainHome(host, req);
        return;
      }
      statusLine.textContent = '已保存到 ' + (res.data.persistence_path || '本机数据目录') + '，下次周期生效，重启保留。';
      if (typeof renderBrainHome === 'function') renderBrainHome(host, req);
    });
    runBtn.addEventListener('click', async () => {
      runBtn.disabled = true;
      statusLine.textContent = '正在执行增量巩固检查…';
      const res = await reqJson(req, '/api/brain/consolidation/run', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ force: false }),
      });
      runBtn.disabled = false;
      if (!res.ok) {
        statusLine.textContent = res.data?.error || res.data?.reason || '巩固运行失败。';
        return;
      }
      const st = res.data?.status || '';
      const rsn = res.data?.reason || '';
      statusLine.textContent = st === 'completed'
        ? '本次巩固已完成，结果已写入治理链路。'
        : `已跳过或未执行：${rsn || st || '暂无新增可巩固素材'}`;
      if (typeof renderBrainHome === 'function') renderBrainHome(host, req);
    });
    viewBtn.addEventListener('click', () => window.veilWorkspace?.go('brain-cognition'));
    actions.append(saveBtn, runBtn, viewBtn);
    sub.append(head, grid, summaryLine, actions, statusLine);
    return sub;
  }

  async function openMemoryProposals(req, memoryId, refresh) {
    const query = '/api/brain/memory-proposals?status=pending'
      + (memoryId ? '&memory_id=' + encodeURIComponent(memoryId) : '');
    const res = await reqJson(req, query);
    const items = (res.data && res.data.items) || [];
    openBrainModal('重评建议', '证据驱动的长期重要度建议；降权、置顶、锁定与重要记忆都要你确认，每次应用都会留下版本', body => {
      if (!items.length) {
        body.append(el('p', '', '当前没有待确认的重评建议。'));
        return;
      }
      for (const p of items) {
        const card = el('div', 'veil-subpanel');
        card.append(el('strong', '', (p.title || p.memory_id) + ' · 重要度 ' + p.current_importance + ' → ' + p.proposed_importance));
        card.append(el('small', 'muted', '置信度 ' + Math.round((p.confidence || 0) * 100) + '% · 触发 ' + (p.trigger || '') + ' · 策略 ' + (p.policy_version || '')));
        if (Array.isArray(p.reasons) && p.reasons.length) {
          const ul = el('ul', 'flat-list');
          for (const r of p.reasons) ul.append(el('li', '', (r.label || r.code) + '：' + (r.detail || '')));
          card.append(ul);
        }
        if (Array.isArray(p.evidence) && p.evidence.length) {
          const ev = el('details', 'tech-evidence');
          ev.append(el('summary', '', '查看证据引用'));
          const ul = el('ul', 'flat-list');
          for (const e of p.evidence) ul.append(el('li', '', (e.kind || '') + ' · ' + (e.ref || '') + ' · ' + (e.detail || '')));
          ev.append(ul);
          card.append(ev);
        }
        const actions = el('div', 'workspace-links');
        const accept = btn('接受并写入版本', 'sm primary');
        const reject = btn('拒绝', 'sm');
        const line = el('small', 'muted', '');
        accept.addEventListener('click', async () => {
          accept.disabled = true;
          const out = await reqJson(req, '/api/brain/memory-proposal', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ proposal_id: p.proposal_id, action: 'accept' }),
          });
          accept.disabled = false;
          line.textContent = out.ok && out.data?.ok ? '已应用，可在记忆详情里查看版本或撤回。' : (out.data?.error || '应用失败。');
          if (out.ok && out.data?.ok) {
            if (typeof refresh === 'function') refresh();
            card.remove();
          }
        });
        reject.addEventListener('click', async () => {
          reject.disabled = true;
          const out = await reqJson(req, '/api/brain/memory-proposal', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ proposal_id: p.proposal_id, action: 'reject' }),
          });
          reject.disabled = false;
          line.textContent = out.ok && out.data?.ok ? '已拒绝；同类建议近期不会重复。' : (out.data?.error || '拒绝失败。');
          if (out.ok && out.data?.ok) {
            if (typeof refresh === 'function') refresh();
            card.remove();
          }
        });
        actions.append(accept, reject);
        card.append(actions, line);
        body.append(card);
      }
    });
  }

  async function renderMemoryReevalHistory(req, item, refresh) {
    const res = await reqJson(req, '/api/brain/memory-proposals?memory_id=' + encodeURIComponent(item.memory_id) + '&limit=30');
    const box = el('div', 'veil-subpanel');
    box.append(el('strong', '', '重评历史'));
    const items = (res.data && res.data.items) || [];
    if (!items.length) {
      box.append(el('p', '', '还没有重评记录。新经历积累到有证据时会自动生成。'));
      return box;
    }
    for (const p of items) {
      const row = el('div', 'flat-entry');
      const statusLabel = { applied: '已应用', pending: '待确认', rejected: '已拒绝', reverted: '已撤回', superseded: '已失效' }[p.status] || p.status;
      row.append(el('strong', '', '重要度 ' + p.current_importance + ' → ' + p.proposed_importance + ' · ' + statusLabel));
      row.append(el('small', 'muted', (p.created_at || '') + ' · ' + (p.trigger || '') + (p.auto_applied ? ' · 自动' : '')));
      const ul = el('ul', 'flat-list');
      for (const r of p.reasons || []) ul.append(el('li', '', (r.label || r.code) + '：' + (r.detail || '')));
      row.append(ul);
      if (p.status === 'applied') {
        const revert = btn('撤回这次重评', 'sm');
        const line = el('small', 'muted', '');
        revert.addEventListener('click', async () => {
          revert.disabled = true;
          const out = await reqJson(req, '/api/brain/memory-proposal', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ proposal_id: p.proposal_id, action: 'revert', note: '界面撤回' }),
          });
          revert.disabled = false;
          line.textContent = out.ok && out.data?.ok ? '已撤回，重要度回到 ' + out.data.importance + '。' : (out.data?.error || '撤回失败。');
          if (out.ok && out.data?.ok && typeof refresh === 'function') refresh();
        });
        row.append(revert, line);
      }
      box.append(row);
    }
    return box;
  }

  // =========================================================================
  // 1. P4 Memory Overview (brain-home)
  // =========================================================================
  async function renderBrainHome(host, req) {
    host.replaceChildren(el('p', '', '正在汇总 VEIL Brain 记忆监控数据…'));
    const [{ ok, data }, { ok: gOk, data: gData }] = await Promise.all([
      reqJson(req, '/api/brain/overview'),
      reqJson(req, '/api/brain/growth?range=7d'),
    ]);
    if (!ok || !data || !data.counts) {
      host.replaceChildren(renderEmptyState('暂时无法读取记忆监控数据', '请确认当前角色目录与后端服务正常。'));
      return;
    }

    const c = data.counts;
    const hSum = data.health_summary;
    healthWarnFlag = Boolean(hSum && (hSum.warn_count || hSum.error_count));

    // 1. Top KPI row
    const kpiGrid = el('div', 'kpi-grid');
    const kpiDefs = [
      { label: '活跃记忆', val: c.active ?? 0, sub: `置顶 ${c.pinned ?? 0} · 归档 ${c.archived ?? 0}`, page: 'memory' },
      { label: '共同经历', val: c.events_total ?? 0, sub: `待重整 ${c.events_pending_story ?? 0} · 待复核 ${c.events_pending_review ?? 0}`, page: 'memory' },
      { label: '本周新增', val: `+${c.week_added ?? 0}`, sub: `待补向量 ${c.pending_vector ?? 0} · 墓碑 ${c.tombstones ?? 0}` },
      { label: '本周修订', val: `${c.week_updated ?? 0}`, sub: `最后更新 ${formatTime((gData && gData.summary && gData.summary.last_updated_at) || new Date().toISOString())}` },
    ];
    for (const k of kpiDefs) {
      const card = el('article', 'veil-card kpi-card');
      const top = el('div', 'kpi-top');
      top.append(el('span', '', k.label), k.page ? el('span', 'kpi-arrow', '→') : el('span', '', ''));
      card.append(top, el('div', 'kpi-val', k.val), el('div', 'kpi-sub', k.sub));
      if (k.page) card.addEventListener('click', () => window.veilWorkspace?.go(k.page));
      kpiGrid.append(card);
    }

    // 2. Six-Layer Memory System (Compact 3x2 grid & real toggles)
    const layerCard = el('article', 'veil-card');
    const layerHead = el('div', 'veil-card-head');
    layerHead.append(el('h3', '', '六层记忆系统'), el('span', 'muted', '运行状态与控制'));
    const layerGrid = el('div', 'six-layer-grid');
    for (const layer of data.layers || []) {
      const item = el('div', 'layer-item');
      const top = el('div', 'layer-item-top');
      top.append(el('strong', '', layer.name));
      if (layer.toggle_key && !layer.protected) {
        const sw = el('button', 'workspace-switch');
        sw.type = 'button';
        sw.setAttribute('role', 'switch');
        sw.setAttribute('aria-checked', String(Boolean(layer.enabled)));
        sw.setAttribute('aria-label', `${layer.name}开关`);
        sw.title = layer.enabled ? '点击关闭' : '点击启用';
        sw.addEventListener('click', async () => {
          const nextVal = !Boolean(layer.enabled);
          sw.disabled = true;
          const res = await reqJson(req, '/api/brain/layer-toggle', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ layer_id: layer.id, enabled: nextVal }),
          });
          sw.disabled = false;
          if (!res.ok || !res.data?.ok) {
            alert(res.data?.error || '切换失败，已恢复原状态');
            return;
          }
          layer.enabled = Boolean(res.data.enabled);
          sw.setAttribute('aria-checked', String(layer.enabled));
          renderBrainHome(host, req);
        });
        top.append(sw);
      } else {
        top.append(pill(layer.status_text || '受保护', layer.tone || 'good'));
      }
      item.append(top);
      if (layer.toggle_key && !layer.protected && layer.status_text) {
        item.append(pill(layer.status_text, layer.tone || ''));
      }
      item.append(el('small', '', layer.detail || ''));
      if (layer.protected && layer.protected_reason) {
        item.append(el('small', 'muted', layer.protected_reason));
      }
      if (layer.id === 'cognition' && typeof layer.budget_max === 'number') {
        const meter = el('div', 'budget-meter');
        const fill = el('div');
        const pct = Math.min(100, Math.round(((layer.budget_used || 0) / Math.max(1, layer.budget_max)) * 100));
        fill.style.width = `${pct}%`;
        fill.style.background = pct > 90 ? 'var(--bad, #c0392b)' : 'var(--veil-accent)';
        meter.append(fill);
        item.append(meter);
      }
      layerGrid.append(item);
    }
    layerCard.append(layerHead, layerGrid);

    // 2b. Candidate expansion control (the recall judge still makes the semantic choice).
    if (data.recall_association && Array.isArray(data.recall_association.controls) && data.recall_association.controls.length) {
      const assoc = data.recall_association;
      const assocSub = el('div', 'veil-subpanel');
      assocSub.style.marginTop = '10px';
      const assocHead = el('div', 'veil-card-head');
      const modeTone = assoc.effective_mode === 'disabled' ? '' : 'good';
      const assocHeadBadges = el('div', 'inline-pills');
      assocHeadBadges.append(pill(assoc.status_text || assoc.effective_mode, modeTone));
      assocHead.append(
        el('strong', '', '联想候选'),
        assocHeadBadges,
      );
      const assocGrid = el('div', 'six-layer-grid');
      assocGrid.style.gridTemplateColumns = 'repeat(auto-fit, minmax(240px, 1fr))';
      for (const ctrl of assoc.controls) {
        const item = el('div', 'layer-item');
        const top = el('div', 'layer-item-top');
        top.append(el('strong', '', ctrl.name));
        const sw = el('button', 'workspace-switch');
        sw.type = 'button';
        sw.setAttribute('role', 'switch');
        sw.setAttribute('aria-checked', String(Boolean(ctrl.enabled)));
        sw.setAttribute('aria-label', `${ctrl.name}开关`);
        sw.title = ctrl.enabled ? '点击关闭' : '点击启用';
        sw.addEventListener('click', async () => {
          const nextVal = !Boolean(ctrl.enabled);
          sw.disabled = true;
          const res = await reqJson(req, '/api/brain/layer-toggle', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ layer_id: ctrl.id, enabled: nextVal }),
          });
          sw.disabled = false;
          if (!res.ok || !res.data?.ok) {
            alert(res.data?.error || '切换失败，已恢复原状态');
            return;
          }
          ctrl.enabled = Boolean(res.data.enabled);
          sw.setAttribute('aria-checked', String(ctrl.enabled));
          renderBrainHome(host, req);
        });
        top.append(sw);
        item.append(top);
        if (ctrl.status_text) {
          item.append(pill(ctrl.status_text, ctrl.tone || ''));
        }
        item.append(el('small', '', ctrl.detail || ''));
        assocGrid.append(item);
      }
      assocSub.append(assocHead, assocGrid);
      layerCard.append(assocSub);
    }

    // 2c. P6-S6-1 memory weights: activation, protective decay and versioned re-evaluation.
    const [weightsRes, consRes] = await Promise.all([
      reqJson(req, '/api/brain/memory-weights'),
      reqJson(req, '/api/brain/consolidation'),
    ]);
    if (weightsRes.ok && weightsRes.data?.available) {
      layerCard.append(buildMemoryWeightsPanel(req, host, weightsRes.data));
    }
    if (consRes.ok && consRes.data?.available) {
      layerCard.append(buildConsolidationPanel(req, host, consRes.data));
    }

    // 3. Memory Growth Analysis & One-Click Report
    const chartCard = el('article', 'veil-card');
    const chartHead = el('div', 'veil-card-head');
    chartHead.append(el('h3', '', '记忆增长分析'));
    const rangeSeg = el('div', 'seg-tabs');
    const rangeBtns = [
      { key: 'today', label: '今日' },
      { key: '7d', label: '近 7 天' },
      { key: '30d', label: '近 30 天' },
      { key: 'custom', label: '自定义' },
    ];
    let currentRange = '7d';
    let currentView = 'added_updated';
    let currentGrowth = gData || { summary: {}, days: [] };
    let selectedChartDate = '';

    const customWrap = el('div', 'inline-controls');
    customWrap.hidden = true;
    const fromInp = el('input', 'veil-input');
    fromInp.type = 'date';
    const toInp = el('input', 'veil-input');
    toInp.type = 'date';
    const applyCustom = btn('应用', 'sm');
    customWrap.append(fromInp, el('span', '', '至'), toInp, applyCustom);

    const viewSeg = el('div', 'seg-tabs');
    const viewDefs = [
      { key: 'added_updated', label: '新增与修订' },
      { key: 'cumulative', label: '累计与净增长' },
      { key: 'events', label: '事件新建与更新' },
      { key: 'types', label: '类型分布' },
    ];

    const legendBox = el('div', 'chart-legend');
    const chartFrame = el('div', 'growth-chart-frame');
    const axisY = el('div', 'growth-axis-y');
    const plotArea = el('div', 'growth-plot');
    const axisX = el('div', 'growth-axis-x');
    chartFrame.append(axisY, plotArea, axisX);

    const dayDrillBox = el('div', 'veil-subpanel');
    dayDrillBox.hidden = true;

    let dayChangeSeq = 0;
    const loadDayChanges = async dateStr => {
      const seq = ++dayChangeSeq;
      selectedChartDate = dateStr;
      drawGrowthChart();
      dayDrillBox.hidden = false;
      dayDrillBox.replaceChildren(el('p', 'muted', `正在加载 ${dateStr} 的实际记忆变更…`));
      const res = await reqJson(req, `/api/brain/day-changes?date=${encodeURIComponent(dateStr)}`);
      if (seq !== dayChangeSeq) return;
      if (!res.ok || !res.data) {
        dayDrillBox.replaceChildren(el('p', 'muted', '无法加载当日变更明细。'));
        return;
      }
      const head = el('div', 'veil-card-head');
      head.append(el('strong', '', `${dateStr} 实际变更明细（${res.data.changes.length} 条）`));
      const closeBtn = btn('收起', 'sm');
      closeBtn.addEventListener('click', () => {
        selectedChartDate = '';
        dayDrillBox.hidden = true;
        drawGrowthChart();
      });
      head.append(closeBtn);
      const list = el('div', 'stack-sm');
      if (!res.data.changes.length) {
        list.append(el('p', 'muted', '当天无实际记忆或事件内容变更。'));
      } else {
        for (const ch of res.data.changes.slice(0, 20)) {
          const row = el('div', 'flat-entry');
          row.append(
            el('strong', '', `${ch.kind_label || '变更'} · ${ch.title || ch.memory_id}`),
            el('small', 'muted', `${formatTime(ch.time)} · ${ch.summary || ''}`),
          );
          list.append(row);
        }
      }
      if (res.data.maintenance_logs && res.data.maintenance_logs.length) {
        const det = el('details');
        det.append(el('summary', '', `已折叠 ${res.data.maintenance_logs.length} 条无内容变更的系统维护日志`));
        for (const m of res.data.maintenance_logs) {
          det.append(el('div', 'muted', `${formatTime(m.time)} · ${m.operation} (${m.status})`));
        }
        list.append(det);
      }
      dayDrillBox.replaceChildren(head, list);
    };

    const mkLegendItem = (dotCls, text) => {
      const item = el('span', 'legend-item');
      item.append(el('span', `legend-dot ${dotCls}`), el('span', '', text));
      return item;
    };

    const drawGrowthChart = () => {
      const days = currentGrowth.days || [];
      const sum = currentGrowth.summary || {};
      legendBox.replaceChildren();
      axisY.replaceChildren();
      plotArea.replaceChildren();
      axisX.replaceChildren();

      if (currentView === 'types') {
        const byType = sum.by_type || {};
        const entries = Object.entries(byType).sort((a, b) => b[1] - a[1]);
        const totalCnt = entries.reduce((acc, [, v]) => acc + v, 0) || 1;
        legendBox.append(
          mkLegendItem('new', `记忆类型分布（共 ${entries.length} 类 · ${totalCnt} 条）`),
        );
        chartFrame.style.display = 'block';
        axisY.hidden = true;
        axisX.hidden = true;
        if (!entries.length) {
          plotArea.append(el('p', 'muted', '暂无记忆类型分布数据'));
          return;
        }
        const maxT = Math.max(1, ...entries.map(([, v]) => v));
        const list = el('div', 'type-dist-list');
        for (const [k, v] of entries) {
          const row = el('div', 'type-dist-row');
          const track = el('div', 'type-dist-track');
          const fill = el('div', 'type-dist-fill');
          fill.style.width = `${Math.max(4, Math.round((v / maxT) * 100))}%`;
          track.append(fill);
          const pct = Math.round((v / totalCnt) * 100);
          row.append(
            el('span', '', labelMemoryType(k)),
            track,
            el('span', 'type-dist-val', `${v} 条 (${pct}%)`),
          );
          list.append(row);
        }
        plotArea.append(list);
        return;
      }

      chartFrame.style.display = 'grid';
      axisY.hidden = false;
      axisX.hidden = false;

      if (currentView === 'cumulative') {
        legendBox.append(
          mkLegendItem('new', `活跃存量（当前 ${sum.total_active ?? 0} 条 · 累计创建 ${sum.total_created ?? sum.total_active ?? 0} 条）`),
          mkLegendItem('soft', `区间净增长 ${sum.net_growth >= 0 ? '+' : ''}${sum.net_growth ?? 0}`),
        );
        if (sum.history_incomplete && sum.history_incomplete_reason) {
          legendBox.append(pill(`历史不完整：${sum.history_incomplete_reason}`, 'warn'));
        }
        const vals = days.map(pt => pt.cumulative || 0);
        const minV = Math.max(0, Math.min(...vals, 0));
        const maxV = Math.max(minV + 1, ...vals);
        const midV = Math.round((minV + maxV) / 2);
        axisY.append(el('span', '', `${maxV}`), el('span', '', `${midV}`), el('span', '', `${minV}`));

        const svgNS = 'http://www.w3.org/2000/svg';
        const svg = document.createElementNS(svgNS, 'svg');
        svg.setAttribute('class', 'growth-line-svg');
        svg.setAttribute('viewBox', '0 0 600 164');
        svg.setAttribute('preserveAspectRatio', 'none');

        const n = Math.max(1, days.length);
        const coords = days.map((pt, idx) => {
          const x = n === 1 ? 300 : 28 + (idx / (n - 1)) * 544;
          const ratio = ((pt.cumulative || 0) - minV) / Math.max(1, maxV - minV);
          const y = 144 - ratio * 114;
          return { x, y, pt };
        });

        if (coords.length >= 2) {
          const areaD = `M ${coords[0].x} 152 ` + coords.map(c => `L ${c.x} ${c.y}`).join(' ') + ` L ${coords[coords.length - 1].x} 152 Z`;
          const areaPath = document.createElementNS(svgNS, 'path');
          areaPath.setAttribute('class', 'growth-line-area');
          areaPath.setAttribute('d', areaD);
          svg.appendChild(areaPath);

          const lineD = coords.map((c, i) => `${i === 0 ? 'M' : 'L'} ${c.x} ${c.y}`).join(' ');
          const linePath = document.createElementNS(svgNS, 'path');
          linePath.setAttribute('class', 'growth-line-stroke');
          linePath.setAttribute('d', lineD);
          svg.appendChild(linePath);
        }

        const labelStep = n > 14 ? Math.ceil(n / 7) : 1;
        coords.forEach(({ x, y, pt }, idx) => {
          const g = document.createElementNS(svgNS, 'g');
          g.setAttribute('class', 'growth-point-group');
          g.setAttribute('aria-selected', String(pt.date === selectedChartDate));
          g.addEventListener('click', () => loadDayChanges(pt.date));

          const dot = document.createElementNS(svgNS, 'circle');
          dot.setAttribute('class', 'growth-point-dot');
          dot.setAttribute('cx', String(x));
          dot.setAttribute('cy', String(y));
          dot.setAttribute('r', pt.date === selectedChartDate ? '6' : '4.5');
          g.appendChild(dot);

          if (idx % labelStep === 0 || idx === n - 1 || pt.date === selectedChartDate) {
            const txt = document.createElementNS(svgNS, 'text');
            txt.setAttribute('class', 'growth-point-label');
            txt.setAttribute('x', String(x));
            txt.setAttribute('y', String(Math.max(14, y - 10)));
            const netStr = pt.net_growth ? ` (${pt.net_growth >= 0 ? '+' : ''}${pt.net_growth})` : '';
            txt.textContent = `${pt.cumulative || 0}${n <= 10 ? netStr : ''}`;
            g.appendChild(txt);
          }

          const titleEl = document.createElementNS(svgNS, 'title');
          titleEl.textContent = `${pt.date} 累计 ${pt.cumulative || 0}（净增长 ${pt.net_growth >= 0 ? '+' : ''}${pt.net_growth || 0}）`;
          g.appendChild(titleEl);
          svg.appendChild(g);

          const xLbl = el('span', '', (idx % labelStep === 0 || idx === n - 1) ? pt.label : '');
          axisX.append(xLbl);
        });
        plotArea.append(svg);
        return;
      }

      if (currentView === 'events') {
        legendBox.append(
          mkLegendItem('new', `新建事件 (${sum.events_created ?? 0})`),
          mkLegendItem('revised', `事件更新 (${sum.events_updated ?? 0})`),
        );
      } else {
        legendBox.append(
          mkLegendItem('new', `新增记忆 (${sum.actual_added ?? 0})`),
          mkLegendItem('revised', `修订次数 (${sum.actual_updated ?? 0})`),
        );
      }

      const maxVal = Math.max(
        1,
        ...days.map(pt => (currentView === 'events'
          ? (pt.events_created || 0) + (pt.events_updated || 0)
          : (pt.added || 0) + (pt.updated || 0))),
      );
      axisY.append(el('span', '', `${maxVal}`), el('span', '', `${Math.round(maxVal / 2)}`), el('span', '', '0'));

      const barsWrap = el('div', 'growth-bars-wrap');
      const labelStep = days.length > 14 ? Math.ceil(days.length / 7) : 1;
      days.forEach((pt, idx) => {
        const col = el('div', 'growth-col');
        col.setAttribute('role', 'button');
        col.setAttribute('tabindex', '0');
        col.setAttribute('aria-selected', String(pt.date === selectedChartDate));
        col.dataset.date = pt.date;
        col.title = `点击查看 ${pt.date} 变更明细`;
        col.addEventListener('click', () => loadDayChanges(pt.date));
        col.addEventListener('keydown', e => {
          if (e.key === 'Enter' || e.key === ' ') { e.preventDefault(); loadDayChanges(pt.date); }
        });

        const v1 = currentView === 'events' ? (pt.events_created || 0) : (pt.added || 0);
        const v2 = currentView === 'events' ? (pt.events_updated || 0) : (pt.updated || 0);
        const totalDay = v1 + v2;
        if (totalDay > 0 || days.length <= 10) {
          col.append(el('span', 'bar-val-label', `${totalDay}`));
        }

        const stack = el('div', 'bar-stack');
        const h1 = Math.round((v1 / maxVal) * 118);
        const h2 = Math.round((v2 / maxVal) * 118);
        const segNew = el('div', 'bar-seg-new');
        segNew.style.height = `${h1}px`;
        segNew.title = currentView === 'events' ? `${pt.date} 新建事件 ${v1}` : `${pt.date} 新增 ${v1}`;
        const segRev = el('div', 'bar-seg-revised');
        segRev.style.height = `${h2}px`;
        segRev.title = currentView === 'events' ? `${pt.date} 更新事件 ${v2}` : `${pt.date} 修订 ${v2}`;
        stack.append(segNew, segRev);
        col.append(stack);
        barsWrap.append(col);

        axisX.append(el('span', '', (idx % labelStep === 0 || idx === days.length - 1) ? pt.label : ''));
      });
      plotArea.append(barsWrap);
    };

    let growthSeq = 0;
    const reloadGrowth = async (rangeKey, fDate = '', tDate = '') => {
      const seq = ++growthSeq;
      currentRange = rangeKey;
      for (const b of rangeSeg.children) {
        b.setAttribute('aria-pressed', String(b.dataset.range === rangeKey));
      }
      customWrap.hidden = rangeKey !== 'custom';
      const qs = new URLSearchParams({ range: rangeKey });
      if (fDate) qs.set('from_date', fDate);
      if (tDate) qs.set('to_date', tDate);
      const res = await reqJson(req, `/api/brain/growth?${qs.toString()}`);
      if (seq !== growthSeq) return;
      if (res.ok && res.data) {
        currentGrowth = res.data;
        drawGrowthChart();
      }
    };

    for (const rb of rangeBtns) {
      const b = el('button', '', rb.label);
      b.type = 'button';
      b.dataset.range = rb.key;
      b.setAttribute('aria-pressed', String(rb.key === currentRange));
      b.addEventListener('click', () => {
        if (rb.key === 'custom') {
          currentRange = 'custom';
          customWrap.hidden = false;
          for (const ch of rangeSeg.children) ch.setAttribute('aria-pressed', String(ch.dataset.range === 'custom'));
        } else {
          reloadGrowth(rb.key);
        }
      });
      rangeSeg.append(b);
    }
    applyCustom.addEventListener('click', () => reloadGrowth('custom', fromInp.value, toInp.value));
    chartHead.append(rangeSeg);

    for (const vd of viewDefs) {
      const b = el('button', '', vd.label);
      b.type = 'button';
      b.dataset.view = vd.key;
      b.setAttribute('aria-pressed', String(vd.key === currentView));
      b.addEventListener('click', () => {
        currentView = vd.key;
        for (const ch of viewSeg.children) ch.setAttribute('aria-pressed', String(ch.dataset.view === currentView));
        drawGrowthChart();
      });
      viewSeg.append(b);
    }

    // One-click Growth & Change Report controls
    const reportBar = el('div', 'inline-controls');
    const chkContent = el('input');
    chkContent.type = 'checkbox';
    chkContent.checked = true;
    const lblContent = el('label', 'inline-check');
    lblContent.append(chkContent, '包含记忆正文');
    const chkHealth = el('input');
    chkHealth.type = 'checkbox';
    const lblHealth = el('label', 'inline-check');
    lblHealth.append(chkHealth, '合并健康巡检');

    const copySummaryBtn = btn('复制摘要报告', 'sm');
    const copyFullBtn = btn('复制完整诊断报告', 'primary sm');
    const previewReportBtn = btn('预览报告', 'sm');
    previewReportBtn.hidden = true;
    const exportBtn = btn('导出报告', 'sm');
    const reportStatus = el('span', 'muted');
    let lastReportMarkdown = '';

    const fetchAndCopyReport = async (fmt, download = false) => {
      const s = currentGrowth.summary || {};
      const qs = new URLSearchParams({
        from_date: s.from_date || '',
        to_date: s.to_date || '',
        include_content: chkContent.checked ? '1' : '0',
        include_health: chkHealth.checked ? '1' : '0',
        format: fmt,
      });
      reportStatus.textContent = '生成中…';
      const res = await reqJson(req, `/api/brain/growth-report?${qs.toString()}`);
      if (!res.ok || !res.data?.markdown) {
        reportStatus.textContent = '生成失败';
        return;
      }
      lastReportMarkdown = res.data.markdown;
      previewReportBtn.hidden = false;
      if (download) {
        const blob = new Blob([res.data.markdown], { type: 'text/markdown;charset=utf-8' });
        const a = document.createElement('a');
        a.href = URL.createObjectURL(blob);
        a.download = `veil-brain-growth-${s.from_date || 'report'}.md`;
        a.click();
        reportStatus.textContent = '已导出报告';
      } else {
        const copied = await copyText(res.data.markdown);
        reportStatus.textContent = copied
          ? (fmt === 'summary' ? '已复制摘要报告 ✓' : '已复制完整报告 ✓')
          : '已生成（点击预览报告查看）';
      }
    };
    copySummaryBtn.addEventListener('click', () => fetchAndCopyReport('summary', false));
    copyFullBtn.addEventListener('click', () => fetchAndCopyReport('full', false));
    previewReportBtn.addEventListener('click', () => {
      if (!lastReportMarkdown) return;
      openBrainModal('记忆增长与变更诊断报告', '本地确定性统计 · 只读快照', body => {
        const copyInModal = btn('复制全文', 'sm primary');
        copyInModal.addEventListener('click', async () => {
          await copyText(lastReportMarkdown);
          copyInModal.textContent = '已复制 ✓';
        });
        body.append(copyInModal, el('pre', 'report-preview-box', lastReportMarkdown));
      });
    });
    exportBtn.addEventListener('click', () => fetchAndCopyReport('full', true));
    reportBar.append(lblContent, lblHealth, copySummaryBtn, copyFullBtn, previewReportBtn, exportBtn, reportStatus);

    drawGrowthChart();
    chartCard.append(chartHead, customWrap, viewSeg, legendBox, chartFrame, dayDrillBox, reportBar);

    // 4. Health Check Summary + On-Demand Modal Inspector (keeps overview compact)
    const healthCard = el('article', 'veil-card');
    const healthHead = el('div', 'veil-card-head');
    healthHead.append(el('h3', '', '健康巡检'));
    const healthActions = el('div', 'inline-controls');
    const expandHealthBtn = btn('展开完整巡检', 'sm');
    expandHealthBtn.addEventListener('click', () => {
      openBrainModal('记忆健康巡检中心', '严格只读核验 · 支持按日期范围检查与报告导出', async body => {
        await renderHealthWorkspace(body, req);
      });
    });
    healthActions.append(expandHealthBtn);
    healthHead.append(healthActions);
    const hSummaryText = hSum
      ? `最近巡检：${formatTime(data.health_scanned_at)} · 状态：${hSum.status_label || hSum.status || '完成'} · 异常 ${hSum.error_count || 0} / 关注 ${hSum.warn_count || 0}`
      : '尚未进行首次检查（点击“展开完整巡检”可执行只读巡检、查看历史报告与配置定期检查）';
    healthCard.append(healthHead, el('p', 'muted', hSummaryText));
    if (hSum) {
      const hPills = el('div', 'inline-controls');
      hPills.append(
        pill(`通过 ${hSum.good_count || 0} 项`, 'good'),
        pill(`需关注 ${(hSum.warn_count || 0) + (hSum.error_count || 0)} 项`, (hSum.warn_count || hSum.error_count) ? 'warn' : 'good'),
      );
      healthCard.append(hPills);
    }

    // 5. Recent Activities (Compact list; click to inspect readable before/after diff & copy report in modal)
    const actCard = el('article', 'veil-card');
    const tlHead = el('div', 'veil-card-head');
    tlHead.append(el('h3', '', '近期记忆与事件轨迹'));
    const tlBtn = btn('打开记忆档案', 'sm');
    tlBtn.addEventListener('click', () => window.veilWorkspace?.go('memory'));
    tlHead.append(tlBtn);
    actCard.append(tlHead);
    const acts = data.activities || [];
    if (!acts.length) {
      actCard.append(renderEmptyState('近期暂无写入动态', '新的对话整理和事件记录会按时间出现在这里。'));
    } else {
      const list = el('div', 'stack-sm');
      for (const act of acts.slice(0, 6)) {
        const row = el('button', 'index-item');
        row.type = 'button';
        const top = el('div', 'index-item-top');
        top.append(el('strong', '', act.title || act.kind_label || '记忆变更'), el('small', '', formatTime(act.time).slice(5, 16)));
        row.append(top, el('small', 'muted', act.meta || act.source || ''));
        row.addEventListener('click', () => {
          openBrainModal(act.title || '记忆变更详情', `来源：${act.source || '记忆系统'} · 时间：${formatTime(act.time)}`, (body, closeModal) => {
            if (act.detail) body.append(el('p', '', act.detail));
            if (act.content) body.append(el('div', 'reader-why', act.content));
            if (Array.isArray(act.diff) && act.diff.length) {
              body.append(el('strong', '', '版本变化对比'), buildReadableDiffNode(act.diff, '', act.content || ''));
            }
            const actBtns = el('div', 'inline-controls');
            const copyActBtn = btn('复制轨迹报告', 'sm primary');
            copyActBtn.addEventListener('click', async () => {
              const repLines = [
                `# 记忆轨迹报告 · ${act.title || ''}`,
                `- 类型：${act.kind_label || act.kind || '变更'}`,
                `- 来源：${act.source || '记忆系统'}`,
                `- 时间：${formatTime(act.time)}`,
                `- 说明：${act.detail || '无'}`,
                act.content ? `\n## 正文内容\n${act.content}` : '',
                Array.isArray(act.diff) && act.diff.length ? `\n## 版本差异\n\`\`\`diff\n${act.diff.join('\n')}\n\`\`\`` : '',
              ].filter(Boolean).join('\n');
              const ok = await copyText(repLines);
              copyActBtn.textContent = ok ? '已复制轨迹报告 ✓' : '复制失败';
            });
            actBtns.append(copyActBtn);
            if (act.event_id || act.memory_id) {
              const jumpBtn = btn(act.event_id ? '查看关联事件' : '定位到记忆档案', 'sm');
              jumpBtn.addEventListener('click', () => {
                closeModal();
                if (act.event_id) window.veilWorkspace?.openEvent(act.event_id);
                else if (act.memory_id) window.veilWorkspace?.openMemory(act.memory_id);
              });
              actBtns.append(jumpBtn);
            }
            body.append(actBtns);
          });
        });
        list.append(row);
      }
      actCard.append(list);
    }

    const bentoSplit = el('div', 'brain-home-bento');
    const bentoSide = el('div', 'brain-home-bento-side');
    bentoSide.append(healthCard, actCard);
    bentoSplit.append(chartCard, bentoSide);

    const wrap = el('div', 'brain-home-compact stack-sm');
    wrap.append(kpiGrid, layerCard, bentoSplit);
    host.replaceChildren(wrap);
  }

  // =========================================================================
  // 2. P4 Memory Library Add-on inside #memory-view (full search, diff, lock)
  // =========================================================================
  function mountMemoryLibraryAddon(req) {
    lastReq = req || lastReq;
    const view = document.getElementById('memory-view');
    if (!view || memoryAddonMounted) return;
    memoryAddonMounted = true;

    const addon = el('section', 'brain-library-shell');
    addon.id = 'brain-library-addon';

    const head = el('div', 'veil-card-head');
    const titleWrap = el('div');
    titleWrap.append(el('h3', '', '记忆档案库'));
    const statsLabel = el('small', '', '支持关键词检索、状态筛选、历史版本对比与安全编辑');
    titleWrap.append(statsLabel);
    const refreshBtn = btn('刷新全库', 'sm primary');
    head.append(titleWrap, refreshBtn);

    const filterBar = el('div', 'filter-bar');
    const qInput = document.createElement('input');
    qInput.type = 'search';
    qInput.placeholder = '搜索标题、正文、为什么记住或 ID…';
    qInput.style.minWidth = '210px';
    qInput.style.flex = '1';

    const mkSelect = (opts) => {
      const sel = document.createElement('select');
      for (const [val, label] of opts) {
        const opt = el('option', '', label);
        opt.value = val;
        sel.append(opt);
      }
      return sel;
    };
    const statusSel = mkSelect([['active', '状态: 活跃'], ['archived', '状态: 已归档'], ['locked', '状态: 已锁定'], ['pending_vector', '状态: 待补向量'], ['all', '状态: 全部']]);
    const kindSel = mkSelect([['all', '类型: 全部'], ['pinned', '仅置顶'], ['event_link', '关联事件'], ['fragment', '短碎片'], ['proposal', '有待重评建议']]);
    const sortSel = mkSelect([['updated', '排序: 最近更新'], ['recalled', '排序: 召回频次'], ['importance', '排序: 重要度'], ['activity', '排序: 活跃度'], ['created', '排序: 创建时间']]);
    filterBar.append(qInput, statusSel, kindSel, sortSel);

    const split = el('div', 'split-reader');
    const listPane = el('div', 'index-pane');
    const readerPane = el('div', 'veil-card reader-pane');
    readerPane.append(renderEmptyState('在左侧选择一条记忆', '可查看为什么记住、来源事件、版本 Diff，或进行安全编辑与归档。'));

    const pager = el('div', 'workspace-links');
    const prevBtn = btn('上一页', 'sm');
    const nextBtn = btn('下一页', 'sm');
    const pageStatus = el('small', '', '');
    pager.append(prevBtn, pageStatus, nextBtn);

    split.append(listPane, readerPane);
    addon.append(head, filterBar, split, pager);
    view.append(addon);

    let state = { offset: 0, limit: 30, selectedId: null, items: [], filtered: 0, listSeq: 0, detailSeq: 0 };
    const drafts = new Map();

    function openDetail(item) {
      state.selectedId = item.memory_id;
      for (const node of listPane.querySelectorAll('.index-item')) {
        node.setAttribute('aria-current', String(node.dataset.memId === item.memory_id));
      }
      readerPane.replaceChildren();

      const badgeRow = el('div', 'index-tags');
      badgeRow.append(pill(labelMemoryType(item.kind), 'rose'), pill(item.bucket === 'archive' ? '已归档' : (item.bucket === 'core' ? '核心' : '动态')));
      if (item.pinned) badgeRow.append(pill('置顶', 'gold'));
      if (item.locked) badgeRow.append(pill('锁定', 'warn'));
      if (item.archived) badgeRow.append(pill('已归档'));
      if (item.vector_state && item.vector_state !== 'ready') badgeRow.append(pill('待补索引', 'warn'));
      if (item.reeval && item.reeval.pending) badgeRow.append(pill('待重评', 'warn'));

      const title = el('h3', 'reader-title', item.title);
      const act = item.activation || {};
      const meta = el('div', 'reader-meta-grid');
      meta.append(
        el('span', '', `编号: ${item.memory_id}`),
        el('span', '', `重要度: ${item.importance ?? '—'} / 10`),
        el('span', '', `更新: ${formatTime(item.updated_at)}`),
        el('span', '', `召回: ${item.recalled ?? 0} 次`),
        el('span', '', `版本: ${item.version_count ?? 0}`),
        el('span', '', `校验: ${shortSha(item.sha256)}`),
        el('span', '', `最近活跃: ${item.last_active ? formatTime(item.last_active) : '—'}`),
        el('span', '', `活跃度: ${act.display ?? 0}% · 送达 ${act.deliveries ?? 0} 次 · 跨 ${act.distinct_days ?? 0} 天 / ${act.distinct_sessions ?? 0} 会话`),
        el('span', '', act.protected ? '保护: 重要或置顶，永不衰减' : (act.decayed ? '活跃度: 已按半衰期衰减' : '活跃度: 未衰减')),
      );

      readerPane.append(badgeRow, title, meta);
      if (item.why) readerPane.append(el('div', 'reader-why', `为什么记住：${item.why}`));

      // Keep the server text and the unsaved draft separate: after a 409 the user must be able
      // to compare them and decide, never have the draft silently replaced or auto-retried.
      const serverBody = item.body_exact ?? item.body ?? '';
      if (item.delete_pending || (!item.archived && !['dynamic', 'permanent'].includes(item.bucket))) {
        readerPane.append(el('p', 'muted', item.delete_pending ? '等待删除审批，暂不可编辑。' : '这条记忆仅供查看。'),
                          el('div', 'reader-prose', serverBody));
        return;
      }
      const draft = drafts.get(item.memory_id);
      const bodyEditor = document.createElement('textarea');
      bodyEditor.rows = 8;
      bodyEditor.style.width = '100%';
      const titleEditor = el('input', 'veil-input');
      const whyEditor = el('textarea', 'veil-input');
      titleEditor.value = item.title ?? '';
      whyEditor.value = item.why ?? '';
      bodyEditor.value = serverBody;
      titleEditor.setAttribute('aria-label', '记忆标题');
      whyEditor.setAttribute('aria-label', '为什么记住');
      bodyEditor.setAttribute('aria-label', '记忆正文');
      const fields = { title: titleEditor, why_remembered: whyEditor, content: bodyEditor };
      const original = Object.fromEntries(Object.entries(fields).map(([key, field]) => [key, field.value]));
      for (const [key, field] of Object.entries(fields)) {
        field.value = draft?.[key] ?? original[key];
        field.addEventListener('input', () => {
          const edited = { ...drafts.get(item.memory_id) };
          if (field.value === original[key]) delete edited[key];
          else edited[key] = field.value;
          if (Object.keys(edited).length) drafts.set(item.memory_id, edited);
          else drafts.delete(item.memory_id);
        });
      }

      const actionStatus = el('p', '', '');
      const draftArea = el('div', '');
      if (draft !== undefined) {
        const box = el('div', 'veil-subpanel');
        box.append(el('p', '', '你有未保存的草稿（基于旧版本）。服务器上的最新版本如下，核对后再决定保存或丢弃。'));
        box.append(el('pre', 'diff-box', serverBody || '（服务器版本为空）'));
        const discard = btn('丢弃我的草稿，改用服务器版本', 'sm');
        discard.addEventListener('click', () => {
          drafts.delete(item.memory_id);
          openDetail(item);
        });
        box.append(discard);
        draftArea.append(box);
      }
      const actions = el('div', 'workspace-links');
      const saveBtn = btn('保存修改', 'sm primary');
      const verBtn = btn('查看历史版本', 'sm');
      const archBtn = btn(item.archived ? '恢复到活跃记忆' : '移入归档', 'sm');
      const delBtn = btn('申请删除', 'sm danger');

      const extraArea = el('div', '');

      saveBtn.addEventListener('click', async () => {
        const submittedDraft = drafts.get(item.memory_id);
        const changes = Object.fromEntries(Object.entries(submittedDraft || {})
          .filter(([key, value]) => value !== original[key]));
        if (!Object.keys(changes).length) {
          actionStatus.textContent = '没有需要保存的修改。';
          return;
        }
        saveBtn.disabled = true;
        actionStatus.textContent = '正在校验 SHA-256 并保存…';
        try {
          const res = await reqJson(lastReq, '/api/memory/edit', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({
              id: item.memory_id,
              changes,
              expected_sha256: item.edit_revision || item.sha256 || '',
            }),
          });
          if (res.status === 409) {
            actionStatus.textContent = '并发冲突 (409)：后台已更新过此记忆。你的草稿仍保留，点击“刷新全库”可对照服务器最新版本后再决定。';
            return;
          }
          if (!res.ok) {
            actionStatus.textContent = res.data?.error || '保存失败。';
            return;
          }
          // If the user kept typing while the request was in flight, that newer draft is theirs.
          if (drafts.get(item.memory_id) === submittedDraft) drafts.delete(item.memory_id);
          actionStatus.textContent = '保存成功！';
          await loadLibrary(item.memory_id);
        } catch (err) {
          actionStatus.textContent = err?.message || '保存失败，草稿仍保留。';
        } finally {
          saveBtn.disabled = false;
        }
      });

      verBtn.addEventListener('click', async () => {
        verBtn.disabled = true;
        try {
          const res = await reqJson(lastReq, '/api/memory/versions', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ id: item.memory_id }),
          });
          extraArea.replaceChildren();
          if (!res.ok) {
            extraArea.append(el('p', '', res.data?.error || '版本读取失败。'));
            return;
          }
          const versions = res.data?.versions || [];
          if (!versions.length) {
            extraArea.append(el('p', '', '暂无历史版本快照。'));
            return;
          }
          for (const v of versions) {
            const entry = el('div', 'flat-entry');
            entry.append(el('strong', '', `${formatTime(v.time)} · ${v.reason || '编辑'}`));
            if (v.diff) entry.append(buildReadableDiffNode(v.diff, v.body, serverBody));
            const restore = btn('恢复成这个版本', 'sm');
            restore.addEventListener('click', async () => {
              restore.disabled = true;
              const result = await reqJson(lastReq, '/api/memory/restore-version', {
                method: 'POST', headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({ id: item.memory_id, index: v.index,
                                       expected_sha256: item.edit_revision || item.sha256 || '' }),
              });
              restore.disabled = false;
              if (result.ok) await loadLibrary(item.memory_id);
              else actionStatus.textContent = result.data?.error || '恢复失败，请稍后重试。';
            });
            entry.append(restore);
            entry.append(el('div', 'reader-prose', v.body || ''));
            extraArea.append(entry);
          }
        } catch (err) {
          extraArea.replaceChildren(el('p', '', err?.message || '版本读取失败。'));
        } finally {
          verBtn.disabled = false;
        }
      });

      archBtn.addEventListener('click', async () => {
        archBtn.disabled = true;
        try {
          const res = await reqJson(lastReq, item.archived ? '/api/memory/unarchive' : '/api/memory/archive', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ id: item.memory_id }),
          });
          if (!res.ok) {
            actionStatus.textContent = res.data?.error || '归档状态切换失败。';
            return;
          }
          actionStatus.textContent = res.data?.message || '';
          await loadLibrary(item.memory_id);
        } catch (err) {
          actionStatus.textContent = err?.message || '归档状态切换失败。';
        } finally {
          archBtn.disabled = false;
        }
      });

      delBtn.addEventListener('click', async () => {
        if (!window.confirm(`确定要对记忆「${item.title}」提交删除请求吗？`)) return;
        const res = await reqJson(lastReq, '/api/memory/delete', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ id: item.memory_id }),
        });
        if (res.ok) {
          if (state.selectedId === item.memory_id) {
            state.detailSeq += 1;
            state.selectedId = null;
            readerPane.replaceChildren(renderEmptyState('在左侧选择一条记忆', '这条记忆已提交删除，详情不再可编辑。'));
          }
          await loadLibrary();
        } else {
          actionStatus.textContent = res.data?.error || '删除失败或已被保护。';
        }
      });

      actions.append(saveBtn, verBtn, archBtn, delBtn);
      const lockBtn = btn(item.locked ? '解锁' : '锁定（他不能改）', 'sm');
      lockBtn.addEventListener('click', async () => {
        lockBtn.disabled = true;
        const result = await reqJson(lastReq, '/api/memory/lock', {
          method: 'POST', headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ id: item.memory_id, locked: !item.locked }),
        });
        lockBtn.disabled = false;
        if (result.ok) await loadLibrary(item.memory_id);
        else actionStatus.textContent = result.data?.error || '锁定状态未保存，请重试。';
      });
      actions.append(lockBtn);
      if (item.peter_after_lan) {
        const seenBtn = btn('他又改了你改过的内容 · 知道了', 'sm');
        seenBtn.addEventListener('click', async () => {
          const result = await reqJson(lastReq, '/api/memory/seen', {
            method: 'POST', headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ id: item.memory_id }),
          });
          if (result.ok) await loadLibrary(item.memory_id);
          else actionStatus.textContent = result.data?.error || '确认未保存，请重试。';
        });
        actions.append(seenBtn);
      }


      if (item.event?.event_id) {
        const evJump = btn(`关联事件：${item.event.title}`, 'sm');
        evJump.addEventListener('click', () => window.veilWorkspace?.openEvent(item.event.event_id));
        actions.append(evJump);
      }

      // P6-S6-1: activation + versioned re-evaluation live next to the existing edit/version tools.
      const reevalArea = el('div', '');
      const reevalActions = el('div', 'workspace-links');
      const reevaluateBtn = btn('重新评估长期重要度', 'sm');
      const historyBtn = btn('查看重评历史', 'sm');
      reevalActions.append(reevaluateBtn, historyBtn);
      reevalArea.append(reevalActions);
      const pendingProposal = item.reeval && item.reeval.pending;
      if (pendingProposal) {
        const p = pendingProposal;
        const card = el('div', 'veil-subpanel');
        card.append(el('strong', '', `待你确认的重评：重要度 ${p.current_importance} → ${p.proposed_importance}`));
        card.append(el('small', 'muted', `置信度 ${Math.round((p.confidence || 0) * 100)}% · 策略 ${p.policy_version || ''}`));
        const ul = el('ul', 'flat-list');
        for (const r of p.reasons || []) ul.append(el('li', '', (r.label || r.code) + '：' + (r.detail || '')));
        card.append(ul);
        const line = el('small', 'muted', '');
        const accept = btn('接受并写入版本', 'sm primary');
        const reject = btn('拒绝', 'sm');
        accept.addEventListener('click', async () => {
          accept.disabled = true;
          const out = await reqJson(req, '/api/brain/memory-proposal', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ proposal_id: p.proposal_id, action: 'accept' }),
          });
          accept.disabled = false;
          if (out.ok && out.data?.ok) {
            await loadLibrary(item.memory_id);
          } else {
            line.textContent = out.data?.error || '应用失败。';
          }
        });
        reject.addEventListener('click', async () => {
          reject.disabled = true;
          const out = await reqJson(req, '/api/brain/memory-proposal', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ proposal_id: p.proposal_id, action: 'reject' }),
          });
          reject.disabled = false;
          if (out.ok && out.data?.ok) {
            await loadLibrary(item.memory_id);
          } else {
            line.textContent = out.data?.error || '拒绝失败。';
          }
        });
        card.append(accept, reject, line);
        reevalArea.append(card);
      }
      reevaluateBtn.addEventListener('click', async () => {
        reevaluateBtn.disabled = true;
        const out = await reqJson(req, '/api/brain/memory-reevaluate', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ id: item.memory_id }),
        });
        reevaluateBtn.disabled = false;
        if (out.ok && out.data?.ok) {
          await loadLibrary(item.memory_id);
        } else {
          const reasons = {
            no_change: '现有证据不足以调整长期重要度。',
            cooldown: '距离上次重评还不到冷却时间。',
            pending_exists: '已有一条待你确认的建议。',
            no_new_evidence: '没有出现新的证据。',
            memory_missing: '这条记忆不存在或已删除。',
          };
          actionStatus.textContent = reasons[out.data?.reason] || out.data?.error || '本次没有可调整的长期重要度证据。';
        }
      });
      historyBtn.addEventListener('click', async () => {
        const old = reevalArea.querySelector('.reeval-history');
        if (old) { old.remove(); return; }
        const box = await renderMemoryReevalHistory(req, item, () => loadLibrary(item.memory_id));
        box.classList.add('reeval-history');
        reevalArea.append(box);
      });
      const raw = el('details', 'tech-evidence');
      const rawText = el('pre', 'reader-prose');
      rawText.style.whiteSpace = 'pre-wrap';
      rawText.style.overflowWrap = 'anywhere';
      raw.append(el('summary', '', '原始文件'), rawText);
      raw.addEventListener('toggle', async () => {
        if (!raw.open || rawText.dataset.loaded) return;
        rawText.textContent = '正在读取…';
        try {
          rawText.textContent = await window.veilReadMemory(item.memory_id);
          rawText.dataset.loaded = 'true';
        } catch (error) {
          rawText.textContent = error.message || '读取失败，请重试。';
        }
      });
      const editFields = el('div', 'stack-sm');
      for (const [label, input] of [['标题', titleEditor], ['为什么记住', whyEditor], ['正文', bodyEditor]]) {
        const field = el('label', 'stack-sm');
        input.style.width = '100%';
        field.append(el('span', 'muted', label), input);
        editFields.append(field);
      }
      readerPane.append(editFields, draftArea, actions, actionStatus, reevalArea, extraArea, raw);
    }

    async function loadLibrary(focusId) {
      if (focusId) state.selectedId = focusId;
      // Snapshot the query and a sequence number: a slower response for an older query must not
      // overwrite a newer filter's list, page number or error state.
      const seq = ++state.listSeq;
      const qs = new URLSearchParams({
        q: qInput.value.trim(),
        status: statusSel.value,
        kind: kindSel.value,
        sort: sortSel.value,
        offset: String(state.offset),
        limit: String(state.limit),
      });
      const { ok, data } = await reqJson(lastReq, `/api/memory/library?${qs}`);
      if (seq !== state.listSeq) return;
      if (!ok || !data) {
        listPane.replaceChildren(el('p', '', '暂时无法加载全量记忆库。'));
        return;
      }
      state.items = data.items || [];
      state.filtered = data.filtered || 0;
      statsLabel.textContent = `总计 ${data.total ?? 0} 条，当前筛选命中 ${state.filtered} 条`;
      pageStatus.textContent = `第 ${Math.floor(state.offset / state.limit) + 1} 页 · 共 ${Math.max(1, Math.ceil(state.filtered / state.limit))} 页`;
      prevBtn.disabled = state.offset <= 0;
      nextBtn.disabled = state.offset + state.limit >= state.filtered;

      listPane.replaceChildren();
      if (!state.items.length) {
        listPane.append(renderEmptyState('无匹配记忆', '请放宽搜索词或筛选状态。'));
        return;
      }
      if (!state.selectedId || !state.items.some(it => it.memory_id === state.selectedId)) {
        state.selectedId = state.items[0].memory_id;
      }
      for (const item of state.items) {
        const card = el('button', 'index-item');
        card.type = 'button';
        card.dataset.memId = item.memory_id;
        card.setAttribute('aria-current', String(item.memory_id === state.selectedId));
        const top = el('div', 'index-item-top');
        top.append(el('strong', '', item.title), el('small', '', formatTime(item.updated_at).slice(0, 10)));
        const tags = el('div', 'index-tags');
        tags.append(pill(labelMemoryType(item.kind)));
        if (item.pinned) tags.append(pill('置顶', 'gold'));
        if (item.recalled) tags.append(pill(`召回 ${item.recalled}`));
        if (item.event?.title) tags.append(pill('关联事件', 'rose'));
        card.append(top, el('div', 'index-preview', item.body || item.why || ''), tags);
        card.addEventListener('click', () => { state.detailSeq += 1; openDetail(item); });
        listPane.append(card);
        if (state.selectedId === item.memory_id) openDetail(item);
      }
    }

    async function openMemoryById(memId) {
      if (!memId) return;
      // Opening one memory must not invalidate the list load that mounted this add-on.
      const seq = ++state.detailSeq;
      const qs = new URLSearchParams({ q: String(memId), status: 'all', kind: 'all',
                                       sort: 'updated', offset: '0', limit: '30' });
      const { ok, data } = await reqJson(lastReq, `/api/memory/library?${qs}`);
      if (seq !== state.detailSeq || !ok || !data) return;
      const item = (data.items || []).find(row => row.memory_id === memId);
      if (!item) return;
      state.selectedId = memId;
      for (const node of listPane.querySelectorAll('.index-item')) {
        node.setAttribute('aria-current', String(node.dataset.memId === memId));
      }
      openDetail(item);
    }

    refreshBtn.addEventListener('click', () => loadLibrary());
    for (const ctrl of [statusSel, kindSel, sortSel]) {
      ctrl.addEventListener('change', () => { state.offset = 0; loadLibrary(); });
    }
    qInput.addEventListener('keydown', e => {
      if (e.key === 'Enter') { state.offset = 0; loadLibrary(); }
    });
    prevBtn.addEventListener('click', () => { state.offset = Math.max(0, state.offset - state.limit); loadLibrary(); });
    nextBtn.addEventListener('click', () => { state.offset += state.limit; loadLibrary(); });

    addon._loadLibrary = loadLibrary;
    addon._openMemoryById = openMemoryById;
    loadLibrary();
  }


  // =========================================================================
  // 4. Relationship & Cognition (brain-cognition)
  // =========================================================================
  const {renderEventsWorkspace, renderCognitionWorkspace} = window.createVeilMemoryEditors({
    el, pill, btn, formatTime, renderEmptyState, reqJson, buildLineDiffNode,
  });
  const {renderRecallWorkspace, renderHealthWorkspace} = window.createVeilBrainDiagnostics({
    el, pill, btn, formatTime, renderEmptyState, reqJson, copyText, openBrainModal,
    setHealthWarning: value => { healthWarnFlag = value; },
  });

  window.veilBrain = {
    isBrainPage: page => BRAIN_PAGES.has(page),
    hasHealthWarnings: () => healthWarnFlag,
    mountMemoryLibraryAddon,
    openMemory(memId) {
      mountMemoryLibraryAddon(lastReq);
      const addon = document.getElementById('brain-library-addon');
      addon?.scrollIntoView({ behavior: 'smooth', block: 'start' });
      addon?._openMemoryById?.(memId);
    },
    openEvent(eventId) {
      const host = document.querySelector('#workspace-events-view .workspace-content');
      if (host) renderEventsWorkspace(host, lastReq, eventId);
    },
    openRecallTurn(turnId) {
      const host = document.querySelector('#brain-recall-view .workspace-content');
      if (host) renderRecallWorkspace(host, lastReq, turnId);
    },
    async renderPage(page, host, req) {
      lastReq = req || lastReq;
      if (page === 'brain-home') return renderBrainHome(host, lastReq);
      if (page === 'workspace-events') return renderEventsWorkspace(host, lastReq);
      if (page === 'brain-cognition') return renderCognitionWorkspace(host, lastReq);
      if (page === 'brain-recall') return renderRecallWorkspace(host, lastReq);
      if (page === 'brain-health') return renderHealthWorkspace(host, lastReq);
    },
  };
})();
