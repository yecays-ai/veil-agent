'use strict';
// Event stories and cognition views with user editing controls.
window.createVeilMemoryEditors = function ({
  el, pill, btn, formatTime, renderEmptyState, reqJson, beginWorkspaceRead, buildLineDiffNode,
  buildReadableDiffNode, labelMemoryType, shortSha,
}) {
  // Small DOM primitives; every text value still goes through el/textContent.
  function group(tag, classes, ...children) {
    const node = el(tag, classes);
    node.append(...children);
    return node;
  }
  function action(label, run, variant = 'sm') {
    const node = btn(label, variant);
    node.addEventListener('click', run);
    return node;
  }
  const sectionHead = (title, badge) => group('div', 'veil-card-head', el('h3', '', title), badge);
  const selectOptions = (options, classes = '') => group('select', classes, ...options.map(([value, label]) =>
    Object.assign(el('option', '', label), {value})));
  const disclosure = (title, ...children) => group('details', '', el('summary', '', title), ...children);
  function indexEntry(title, date, preview, current, open) {
    const row = group('button', 'index-item',
      group('div', 'index-item-top', el('strong', '', title), el('small', '', formatTime(date).slice(0, 10))),
      el('div', 'index-preview', preview));
    row.type = 'button';
    row.setAttribute('aria-current', String(current));
    row.addEventListener('click', open);
    return row;
  }
  const cognitionDrafts = new WeakMap();
  const owns = (host, node) =>
    Boolean(node) && host.children[0] === node && !host.closest?.('[data-page-view]')?.hidden;

  function buildConsolidationPanel(data, refresh) {
    const initial = data.settings || {};
    const eff = data.effective || {};
    const budget = data.budget || {};
    const totals = data.totals || {};
    const sub = el('div', 'veil-subpanel');
    sub.style.marginTop = '10px';
    const head = el('div', 'veil-card-head');
    const tone = eff.code === 'active' ? 'good' : (eff.code === 'budget_exhausted' || eff.code === 'paused_budget_zero' ? 'warn' : '');
    head.append(
      el('strong', '', '后台认知巩固（Dream）'),
      pill('策略 ' + (data.policy_version || 's6-3.v1'), ''),
      pill(eff.status_text || (initial.enabled ? '已启用' : '已关闭（默认关闭）'), tone),
    );
    const summaryLine = el('small', 'muted',
      `今日费用 ¥${budget.spent_cny ?? '0'} / 上限 ¥${budget.daily_cap_cny ?? initial.daily_budget_cny ?? '1'}（余额 ¥${budget.remaining_cny ?? '0'}） · `
      + `今日运行 ${eff.runs_today ?? 0}/${eff.max_runs_per_day ?? initial.max_runs_per_day ?? 2} 次 · `
      + `已处理记忆 ${eff.processed_memories ?? 0} 条 / 自主经历 ${eff.processed_autonomy ?? 0} 条 · `
      + `认知新增 ${totals.cognition_written ?? 0} / 修订 ${totals.cognition_revised ?? 0} / 拦截 ${totals.cognition_blocked ?? 0}`);
    const statusLine = el('small', 'muted', '');
    const runBtn = action('立即运行一次巩固', async () => {
      runBtn.disabled = true;
      statusLine.textContent = '正在执行增量巩固检查…';
      const res = await reqJson('/api/brain/consolidation/run', {force: false});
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
      refresh();
    });
    sub.append(head, summaryLine, group('div', 'workspace-links', runBtn,
      action('查看巩固结果与演化', () => window.veilWorkspace?.go('brain-cognition')),
      action('去预算页编辑巩固设置', () => window.veilWorkspace?.go('bookkeeping','api_budget'))), statusLine);
    return sub;
  }

  function dreamHistoryText(update, relationships) {
    let before = update.replace_old_text || '';
    let after = update.text || '';
    if (update.section === 'relationship' && update.item_id) {
      after ||= relationships.find(item => item.id === update.item_id)?.text || '';
      before ||= relationships.filter(item =>
        item.status === 'outdated' && item.superseded_by === update.item_id
      ).map(item => item.text).filter(Boolean).join('\n');
    }
    return before
      ? `旧：${before}\n新：${after || '已无正文'}`
      : (after || '这条记录未保留正文。');
  }

  async function renderEventsWorkspace(host, focusEventId = null) {
    const previousId = host.querySelector('.index-item[aria-current="true"]')?.dataset.evId;
    if (focusEventId && focusEventId !== previousId) host.querySelector('.reader-pane')?.replaceChildren(el('p', '', '目标事件详情尚未载入。'));
    const loadStatus = beginWorkspaceRead(host, '正在加载共同经历与事件故事…');
    const { ok, data } = await reqJson('/api/memory/events');
    if (!owns(host, loadStatus)) return;
    if (!ok) {
      // 读不到 ≠ 没有：给出可重试的失败态，不渲染“暂无事件故事”。
      loadStatus.replaceChildren(el('p', 'muted', '暂时无法读取共同经历，已加载的内容保留。'),
        action('重试', () => renderEventsWorkspace(host, focusEventId)));
      return;
    }
    const events = data?.events || data?.items || [];
    if (!Array.isArray(events) || !events.length) {
      host.replaceChildren(renderEmptyState('暂无事件故事', '共同经历会在自动梳理后按时间线沉淀在这里。'));
      return;
    }

    const filterInput = document.createElement('input');
    filterInput.type = 'search';
    filterInput.placeholder = '按事件标题或关键字筛选…';
    filterInput.value = focusEventId ? '' : host.querySelector('input[type="search"]')?.value || '';
    filterInput.style.marginBottom = '10px';
    filterInput.style.width = 'min(360px, 100%)';

    const split = el('div', 'split-reader');
    const listPane = el('div', 'index-pane');
    const readerPane = el('article', 'veil-card reader-pane');
    readerPane.append(renderEmptyState('在左侧选择一个事件', '查看完整故事脉络、时间阶段、关联记忆卡与事件整理操作。'));

    let selectedId = focusEventId || (events.some(ev => (ev.event_id || ev.id) === previousId) ? previousId : events[0]?.event_id || events[0]?.id);

    async function loadEventDetail(evId) {
      selectedId = evId;
      for (const n of listPane.querySelectorAll('.index-item')) {
        n.setAttribute('aria-current', String(n.dataset.evId === evId));
      }
      const loading = el('p', '', '正在读取事件详情…');
      readerPane.replaceChildren(loading);
      const res = await reqJson(`/api/memory/event?id=${encodeURIComponent(evId)}`);
      if (!host.contains(filterInput) || readerPane.children[0] !== loading) return;
      if (!res.ok || !res.data) {
        readerPane.replaceChildren(el('p', '', '读取事件详情失败。'));
        return;
      }
      const ev = res.data;
      readerPane.replaceChildren();

      const evStatusMap = {
        open: '进行中（open）',
        uncertain: '自主形成（uncertain · 模型可参考，仍可人工确认或否决）',
        closed: '已结束（closed）',
        resolved: '已解决（resolved）',
      };
      const tags = el('div', 'index-tags');
      if (ev.status) tags.append(pill(evStatusMap[ev.status] || ev.status, ev.status === 'uncertain' ? 'warn' : 'rose'));
      if (ev.pending_review) tags.append(pill('待审核冲突', 'warn'));
      if (ev.dirty) tags.append(pill('待恢复', 'warn'));
      if (ev.pending_stages) tags.append(pill(`${ev.pending_stages} 段待恢复`, 'warn'));
      if (ev.story_pending) tags.append(pill('待重整故事', 'gold'));

      const stages = ev.stages || [];
      const sameTime = ev.first_at && ev.last_at && ev.first_at === ev.last_at;
      const timeLabel = ev.first_at_known === false || ev.last_at_known === false
        ? '发生日期未知' : sameTime
        ? `记录时间: ${formatTime(ev.first_at)}（单阶段记录）`
        : `时间: ${formatTime(ev.first_at)} ~ ${formatTime(ev.last_at)}`;

      readerPane.append(
        tags,
        el('h3', 'reader-title', ev.title || evId),
        el('div', 'reader-meta-grid', `事件ID: ${evId} · ${timeLabel}`),
        el('div', 'reader-prose', ev.story || ev.summary || ev.body || '（暂无事件正文）'),
      );

      const linked = ev.linked_memories || [];
      if (linked.length) {
        const card = group('div', 'veil-card', el('h4', '', `关联记忆卡片 (${linked.length})`),
          group('div', 'workspace-links', ...linked.map(mem =>
            action(mem.title || mem.memory_id, () => window.veilWorkspace?.openMemory(mem.memory_id)))));
        card.style.marginBottom = '12px';
        readerPane.append(card);
      }

      if (stages.length) {
        const stHead = el('h4', '', `阶段与片段 (${stages.length})`);
        const picks = [];
        const tools = el('div', 'workspace-links');
        const target = selectOptions([['', '选择目标经历'], ...events
          .map(row => [row.event_id || row.id, row.title || row.event_id || row.id])
          .filter(([id]) => id !== evId)], 'veil-input');
        target.setAttribute('aria-label', '目标经历');
        const splitBtn = action('拆出所选阶段', () => changeStages(false));
        const moveBtn = action('移到所选经历', () => changeStages(true));
        const status = el('small', 'muted');
        status.setAttribute('role', 'status');
        async function changeStages(move) {
          const ids = picks.filter(p => p.checked).map(p => p.value);
          if (move ? ids.length !== 1 || !target.value : !ids.length || ids.length >= stages.length) {
            status.textContent = move ? '勾选一个阶段并选择目标经历。' : '勾选要拆出的阶段，不能全部拆出。';
            return;
          }
          splitBtn.disabled = moveBtn.disabled = true;
          const result = await reqJson('/api/memory/event/' + (move ? 'move' : 'split'),
            move ? {id: ids[0], to: target.value} : {id: evId, stage_ids: ids});
          splitBtn.disabled = moveBtn.disabled = false;
          if (!result.ok) {
            status.textContent = result.data?.error || '操作失败，请刷新核对后重试。';
            return;
          }
          if (owns(host, filterInput) && readerPane.contains(tags)) {
            await renderEventsWorkspace(host, move ? target.value : result.data.event_id);
          }
        }
        tools.append(target, splitBtn, moveBtn, status);
        const tl = el('ul', 'veil-timeline');
        for (const st of stages) {
          const li = el('li', 'tl-item');
          li.append(el('span', 'tl-dot gold'));
          const card = el('div', 'tl-card');
          const pick = el('input');
          pick.type = 'checkbox';
          pick.value = st.stage_id;
          pick.setAttribute('aria-label', '选择阶段 ' + (st.stage_title || st.stage_id));
          picks.push(pick);
          card.append(pick);
          const stageBody = st.narrative || st.text || st.summary || st.note || st.content || '（该阶段未记录正文）';
          const stageMeta = [st.at_known === false ? `日期未知（记于 ${formatTime(st.saved_at || st.at)}）` : (st.stage_title || formatTime(st.at) || '阶段'), st.state ? `状态: ${st.state}` : ''].filter(Boolean).join(' · ');
          card.append(
            el('div', 'tl-title', stageMeta),
            el('div', 'tl-detail', stageBody),
          );
          if (Array.isArray(st.facts) && st.facts.length) {
            card.append(el('small', 'muted', `阶段要点：${st.facts.join('；')}`));
          } else if (st.facts && typeof st.facts === 'object') {
            const factParts = Object.entries(st.facts)
              .filter(([, v]) => (Array.isArray(v) ? v.length > 0 : Boolean(v)))
              .map(([k, v]) => `${k}: ${Array.isArray(v) ? v.join(', ') : v}`);
            if (factParts.length) card.append(el('small', 'muted', `阶段要点：${factParts.join('；')}`));
          }
          li.append(card);
          tl.append(li);
        }
        readerPane.append(stHead, tools, tl);
      }

      for (const [label, rows, text] of [
        ['历史版本', ev.versions || [], row => row.old_story || row.old_content || ''],
        ['理解变化', ev.belief_history || [], row => row.belief || ''],
      ]) {
        if (!rows.length) continue;
        const history = disclosure(`${label}（${rows.length}）`, ...rows.flatMap(row =>
          [el('small', 'muted', formatTime(row.at)), el('div', 'reader-prose', text(row))]));
        history.className = 'tech-evidence';
        readerPane.append(history);
      }
      if (ev.related?.length) readerPane.append(group('div', 'workspace-links', ...ev.related.map(row =>
        action(row.title || row.event_id, () => loadEventDetail(row.event_id)))));
      const evSources = [...(ev.sources || []),
        ...stages.flatMap(st => Array.isArray(st.evidence) ? st.evidence : [])];
      const srcCard = el('div', 'veil-card');
      srcCard.style.marginTop = '12px';
      srcCard.append(el('h4', '', `原始来源与证据 (${evSources.length})`));
      srcCard.append(evSources.length ? group('ul', 'model-list', ...evSources.map(s =>
        el('li', '', typeof s === 'string' ? s : s.quote || s.text || s.summary || s.source_id || JSON.stringify(s)))) :
        el('p', 'muted', '该事件暂无可追溯的原始聊天证据记录（历史迁移或整理阶段未附带原话引用）。'));
      readerPane.append(srcCard);
    }

    function drawList(q = '') {
      const term = q.trim().toLowerCase();
      listPane.replaceChildren();
      for (const ev of events) {
        const evId = ev.event_id || ev.id;
        const title = ev.title || evId;
        if (term && !`${title} ${ev.summary || ''}`.toLowerCase().includes(term)) continue;
        const item = indexEntry(title, ev.last_at || ev.first_at, ev.summary || ev.story || '', evId === selectedId,
          () => loadEventDetail(evId));
        item.dataset.evId = evId;
        listPane.append(item);
      }
    }

    filterInput.addEventListener('input', () => drawList(filterInput.value));
    drawList(filterInput.value);
    split.append(listPane, readerPane);
    const scrollTop = host.querySelector('.index-pane')?.scrollTop || 0;
    host.replaceChildren(filterInput, split);
    listPane.scrollTop = scrollTop;
    if (selectedId) await loadEventDetail(selectedId);
  }

  async function renderCognitionWorkspace(host) {
    const loading = beginWorkspaceRead(host, '正在加载关系底座与习得认知…');
    let snapshot = await reqJson('/api/peter-page?view=cognition');
    if (!owns(host, loading)) return;
    if (snapshot.status === 403) snapshot = await reqJson('/api/peter-page');
    if (!owns(host, loading)) return;
    const data = snapshot.data || {};
    if (!snapshot.ok) {
      loading.replaceChildren(renderEmptyState('无法读取最新认知记录', snapshot.data?.error || '下方如有内容仍为上次结果；请确认后端正常运行。'),
        action('重试', () => renderCognitionWorkspace(host)));
      return;
    }
    const learned = data.learned || {};
    const [versions, consData] = 'consolidation' in data ? [data.versions, data.consolidation] :
      await Promise.all([
        reqJson('/api/peter-page/versions').then(res => res.data?.items || res.data?.versions || []),
        reqJson('/api/brain/consolidation').then(res => res.ok ? res.data : null),
      ]);
    if (!owns(host, loading)) return;
    const drafts = cognitionDrafts.get(host) || new Map();
    cognitionDrafts.set(host, drafts);

    const relItems = learned.relationship?.items || [];
    const ongoingItems = learned.ongoing?.items || [];

    const activeRel = relItems.filter(it => !it.stale && it.status !== 'outdated');
    const staleRel = relItems.filter(it => it.stale || it.status === 'outdated');
    const closed = it => ['done', 'completed', 'closed', 'archived'].includes(it.status);
    const openOngoing = ongoingItems.filter(it => !closed(it));
    const closedOngoing = ongoingItems.filter(closed);

    const usedBytes = learned.budgets?.used_bytes ?? learned.used_bytes ?? 0;
    const maxBytes = learned.budgets?.max_bytes ?? learned.max_bytes ?? 0;
    const pct = Math.min(100, Math.round((usedBytes / Math.max(1, maxBytes)) * 100));

    // Shared budget summary card
    const budgetCard = el('article', 'veil-card');
    const bHead = sectionHead('关系底座与习得认知 · 四区独立预算', pill(`${usedBytes} / ${maxBytes} B (${pct}%)`, pct > 90 ? 'warn' : 'good'));
    const meter = el('div', 'budget-meter');
    const fill = el('div');
    fill.style.width = `${pct}%`;
    fill.style.background = pct > 90 ? 'var(--bad, #c0392b)' : 'var(--veil-accent)';
    meter.append(fill);
    const bMeta = group('div', 'inline-controls',
      el('span', 'muted', `最后更新：${formatTime(learned.updated_at || learned.relationship?.updated_at) || '未知'}`));
    const bSections = el('div', 'layer-list');
    for (const [key, label] of [['facts', '他记的你'], ['growth', '成长记录'], ['relationship', '关系底座'], ['ongoing', '进行中事项']]) {
      const budget = learned.budgets?.sections?.[key];
      if (!budget) continue;
      bSections.append(group('div', 'layer-item', el('strong', '', label),
        el('small', '', `${budget.used_bytes} / ${budget.max_bytes} B${budget.degraded ? '（超限，待整理）' : ''}`)));
    }
    budgetCard.append(bHead, meter, bSections, bMeta);

    const grid = el('div', 'cognition-grid');

    // Relationship Base
    const isRelInjectable = it => (
      it.status === 'confirmed'
      && !it.prompt_vetoed
      && it.evidence_state !== 'rebutted'
    );
    const confirmed = activeRel.filter(isRelInjectable).length;
    const other = activeRel.length - confirmed;
    const relSummary = !activeRel.length ? '0 条有效' : other
      ? `${activeRel.length} 条已存储 · ${confirmed} 条可注入 · ${other} 条未确认/已降级` : `${confirmed} 条已确认可注入`;
    const relCard = group('article', 'veil-card',
      sectionHead('关系底座', pill(relSummary, confirmed ? 'good' : (activeRel.length ? 'warn' : ''))),
      action('编辑关系', () => window.veilWorkspace.go('peter')));
    if (!activeRel.length) {
      relCard.append(el('p', 'muted', '暂无有效关系底座记录。'));
    } else {
      const list = el('div', 'stack-sm');
      for (const it of activeRel) {
        const row = el('div', 'layer-item');
        row.append(el('div', 'reader-prose', it.text || ''));
        if (it.updated_at || it.source || it.locked || it.stale_ref || it.status) {
          const srcLabel = ({ lan: '你确认的', evidence: '有来源可查', peter: '角色自述' })[it.source] || it.source || '';
          const status = ({ confirmed: '已确认', uncertain: '未确认' })[it.status];
          const injectHint = isRelInjectable(it) ? '可注入' : '当前不注入';
          const badges = [formatTime(it.updated_at), srcLabel, status, injectHint, it.locked && '已锁定',
            it.prompt_vetoed && '已被笔记否决',
            it.evidence_state === 'rebutted' && '证据已被反驳',
            it.stale_ref && '部分引用失效'].filter(Boolean);
          row.append(el('small', 'muted', badges.join(' · ')));
        }
        row.append(disclosure(`查看证据 (${(it.sources || []).length})`, el('small', 'muted',
          it.sources?.length ? `证据引用：${it.sources.join('、')}` : '暂无绑定证据引用（角色自述或早期记录）。')));
        list.append(row);
      }
      relCard.append(list);
    }
    if (staleRel.length) relCard.append(disclosure(`历史/过时关系记录 (${staleRel.length})`,
      ...staleRel.map(it => group('div', 'layer-item', el('p', 'muted', it.text || '')))));

    function sectionCard(key, title) {
      const section = learned.available === false ? null : learned.sections?.[key];
      const card = el('article', 'veil-card');
      const head = el('div', 'veil-card-head');
      const status = el('small', 'muted');
      status.setAttribute('aria-live', 'polite');
      status.dataset.cognitionSection = key;
      const control = btn('编辑', 'sm');
      head.append(el('h3', '', title), pill(`${new Blob([section?.text || '']).size} B`), control);
      const body = el('div', 'reader-prose', section?.text?.trim() || '暂无记录。');
      card.append(head, body, status);
      control.disabled = !section;
      function edit(focus) {
        const draft = drafts.get(key) || { text: section.text || '', updated: section.updated_at };
        const input = el('textarea', 'peter-textarea');
        input.rows = 6;
        input.setAttribute('aria-label', title);
        input.value = draft.text;
        const save = btn('保存', 'sm primary');
        const cancel = btn('取消', 'sm');
        const actions = el('div', 'inline-controls');
        actions.append(save, cancel);
        control.hidden = true;
        body.replaceChildren(input, actions);
        input.addEventListener('input', () => drafts.set(key, { ...draft, text: input.value }));
        cancel.addEventListener('click', () => {
          drafts.delete(key);
          body.textContent = section.text?.trim() || '暂无记录。';
          status.textContent = '';
          control.hidden = false;
        });
        save.addEventListener('click', async () => {
          const submitted = drafts.get(key);
          save.disabled = cancel.disabled = input.readOnly = true;
          const res = await reqJson('/api/peter-page', {
            action: 'save_learned', section: key, text: input.value, expected_updated_at: draft.updated,
          });
          if (!res.ok) {
            status.textContent = `保存失败：${res.data?.error || '请重试'}`;
            save.disabled = cancel.disabled = input.readOnly = false;
            return;
          }
          if (drafts.get(key) === submitted) drafts.delete(key);
          if (!owns(host, budgetCard) || !owns(host, await renderCognitionWorkspace(host))) return;
          const receipt = host.querySelector(`[data-cognition-section="${key}"]`);
          if (receipt) receipt.textContent = '已保存';
        });
        if (focus) input.focus();
      }
      control.addEventListener('click', () => edit(true));
      if (section && drafts.has(key)) edit(false);
      return card;
    }
    const ongoingCard = group('article', 'veil-card', sectionHead('进行中事项', pill(`${openOngoing.length} 项`)),
      openOngoing.length ? group('div', 'stack-sm', ...openOngoing.map(it =>
        group('div', 'layer-item', el('div', 'reader-prose', it.text || '')))) : el('p', 'muted', '暂无进行中事项。'));
    if (closedOngoing.length) ongoingCard.append(disclosure(`已结束事项 (${closedOngoing.length})`,
      ...closedOngoing.map(it => el('p', 'muted', it.text || ''))));
    grid.append(relCard, sectionCard('facts', '他记的你'), ongoingCard, sectionCard('growth', '成长记录'));

    // P6-S6-3: Consolidation results, evidence provenance, cognitive evolution & historical experience candidates.
    const consNodes = [];
    if (consData?.available) {
      const eff = consData.effective || {};
      const budget = consData.budget || {};
      const consCard = group('article', 'veil-card',
        sectionHead('后台认知巩固结果与演化记录', pill(eff.status_text || '已关闭', eff.code === 'active' ? 'good' : '')),
        el('small', 'muted',
          `今日费用 ¥${budget.spent_cny ?? '0'} / 上限 ¥${budget.daily_cap_cny ?? '1'} · `
          + `最近运行：${eff.last_run_at ? formatTime(eff.last_run_at) : '暂无'}（${eff.last_status || 'never'}${eff.last_reason ? ' · ' + eff.last_reason : ''}）`),
      );
      const effLabels = {
        effective_confirmed: '已生效（已确认）',
        effective_uncertain: '已写入（未确认）',
        blocked_sovereignty: '已拦截（尊重锁定/纠正/否决）',
        rejected_budget: '未写入（分区预算已满）',
        rejected: '未写入（治理拒绝）',
      };
      const runs = Array.isArray(consData.recent_runs) ? consData.recent_runs : [];
      if (!runs.length) {
        consCard.append(el('p', 'muted', '暂无后台认知巩固记录。可在「记忆监控」或「预算管理」页开启。'));
      } else {
        for (const run of runs.slice(0, 6)) {
          const box = el('div', 'veil-subpanel');
          const res = run.results || {};
          const cogList = Array.isArray(res.cognition_updates) ? res.cognition_updates : [];
          box.append(
            el('strong', '', `${formatTime(run.finished_at || run.started_at)} · ${run.status || ''}${run.reason ? '（' + run.reason + '）' : ''} · ¥${run.cost_cny ?? 0}`),
            el('small', 'muted', `输入：新记忆 ${(run.inputs?.new_memory_ids || []).length} 条 / 历史锚点 ${(run.inputs?.anchor_memory_ids || []).length} 条 / 自主经历 ${(run.inputs?.autonomy_ids || []).length} 条`),
          );
          for (const u of cogList) {
            const row = el('div', 'flat-entry');
            const kindLbl = ({ revision: '修订认知', rewrite: '改写认知' })[u.kind] || '新增认知';
            row.append(
              el('strong', '', `[${kindLbl} · ${u.section}] ${effLabels[u.effective_status] || u.effective_status || ''}`),
              el('div', 'reader-prose', dreamHistoryText(u, relItems)),
              el('small', 'muted', `形成原因：${u.reason || '无'} · 证据来源：${(u.evidence_refs || []).join('、') || '无'}`),
            );
            box.append(row);
          }
          consCard.append(box);
        }
      }

      const p7Items = Array.isArray(consData.experience_candidates) ? consData.experience_candidates : [];
      const p7Card = group('article', 'veil-card', sectionHead('历史情境经验', pill(`${p7Items.length} 条`)));
      if (!p7Items.length) {
        p7Card.append(el('p', 'muted', '暂无历史经验。旧记录保留供查看，不再自动注入。'));
      } else {
        // Surface pending items first and render every returned candidate so none are unreachable.
        const sortedP7 = [...p7Items].sort((a, b) => {
          const rank = s => (s === 'uncertain' ? 0 : s === 'confirmed' ? 1 : 2);
          return rank(a.status) - rank(b.status);
        });
        const p7Row = (item) => {
          const row = el('div', 'layer-item');
          const stLbl = { confirmed: '已确认', uncertain: '自主形成', outdated: '已过时', vetoed: '已否决' }[item.status] || item.status;
          const typeLbl = {
            success: '成功经验', failure: '失败经验',
            unfulfilled_commitment: '未履行承诺', unverified_improvement: '待验证改进',
          }[item.experience_type] || (item.experience_type || '经验');
          const ver = item.verification || {};
          row.append(
            el('strong', '', `[${typeLbl} · ${stLbl}] ${item.trigger_condition || ''}`),
            el('div', 'reader-prose', item.guidance || ''),
            el('small', 'muted',
              `分类：${item.domain || item.kind || '—'} · 证据等级：${item.origin_evidence_tier || '—'} · 来源：${item.promoted_by || '—'}`
              + (item.locked ? ' · 已锁定' : '')),
            el('small', 'muted', `原因：${item.reason || '无'} · 证据：${(item.evidence_refs || []).join('、') || '无'}`
              + ` · 例外：${(item.exceptions || []).join('；') || '无'}`),
            el('small', 'muted',
              `注入 ${ver.exposed_count || 0} · 正向 ${ver.positive_outcomes || 0} · 负向 ${ver.negative_outcomes || 0}`
              + ` · 反驳 ${ver.explicit_rebutted_count || 0} · 悬置 ${ver.explicit_suspended_count || 0}`
              + (ver.review_flag ? ' · 待复核' : '')
              + (item.supersedes ? ` · 替代 ${item.supersedes}` : '')
              + (item.superseded_by ? ` · 已被 ${item.superseded_by} 替代` : '')),
          );
          return row;
        };
        for (const item of sortedP7) p7Card.append(p7Row(item));
        const paging = consData.experience_paging || {};
        let loadedPage = paging.page || 1;
        if (paging.pages && loadedPage < paging.pages) {
          const more = btn('加载更早经验', 'sm');
          more.addEventListener('click', async () => {
            more.disabled = true;
            const next = loadedPage + 1;
            const res = await reqJson(`/api/brain/consolidation?experience_page=${next}&experience_limit=${paging.limit || 100}`);
            if (res.ok && res.data?.available) {
              const pageInfo = res.data.experience_paging || {};
              for (const row of (res.data.experience_candidates || [])) p7Card.append(p7Row(row));
              loadedPage = next;
              if (pageInfo.pages && loadedPage >= pageInfo.pages) more.remove();
            }
            more.disabled = false;
          });
          p7Card.append(more);
        }

      }
      consNodes.push(consCard, p7Card);
    }

    // Versions & Technical Details (expandable per version)
    const techDet = disclosure(`认知版本历史 (${versions.length}) 与技术结构`);
    for (const v of versions) {
      const detail = disclosure(`${formatTime(v.time)} · ${v.reason || v.tool || v.action || '自动更新'}`);
      detail.className = 'layer-item';
      if (v.tool) detail.append(el('small', 'muted', `触发工具：${v.tool}`));
      detail.append(v.diff ? buildLineDiffNode(v.diff) : v.before_text || v.after_text
        ? el('pre', 'diff-box', v.after_text || v.before_text) : el('p', 'muted', '该历史版本未记录文本差异。'));
      techDet.append(detail);
    }
    if (!versions.length) techDet.append(el('p', 'muted', '暂无认知版本变更记录。'));
    host.replaceChildren(budgetCard, grid, ...consNodes, group('article', 'veil-card', techDet));
    return budgetCard;
  }

  const formatVersionCount = count => `版本: ${count ?? 0}`;

  function renderMemoryDetail(item, readerPane, edit, {reopen, refresh, deleted, notify}) {
    const badgeRow = el('div', 'index-tags');
    const bucketLabel = item.archived || item.bucket === 'archive' ? '已归档' : (item.bucket === 'core' ? '核心' : '动态');
    badgeRow.append(pill(labelMemoryType(item.kind), 'rose'), pill(bucketLabel));
    if (item.pinned) badgeRow.append(pill('置顶', 'gold'));
    if (item.locked) badgeRow.append(pill('锁定', 'warn'));
    if (item.vector_state && item.vector_state !== 'ready') badgeRow.append(pill('待补索引', 'warn'));

    const title = el('h3', 'reader-title', item.title);
    const meta = el('div', 'reader-meta-grid');
    meta.append(
      el('span', '', `编号: ${item.memory_id}`),
      el('span', '', `重要度: ${item.importance ?? '—'} / 10`),
      el('span', '', `更新: ${formatTime(item.updated_at)}`),
      el('span', '', `召回: ${item.recalled ?? 0} 次`),
      el('span', '', formatVersionCount(item.version_count)),
      el('span', '', `校验: ${shortSha(item.sha256)}`),
    );

    readerPane.append(badgeRow, title, meta);
    if (item.why) readerPane.append(el('div', 'reader-why', `为什么记住：${item.why}`));

    // Keep the server text and the unsaved draft separate: after a 409 the user must be able
    // to compare them and decide, never have the draft silently replaced or auto-retried.
    const serverBody = item.body_exact ?? item.body ?? '';
    const draft = edit.draft;
    const revision = item.edit_revision || item.sha256 || '';
    const conflicted = Boolean(draft && draft.base !== revision);
    const actionStatus = el('p');
    let saveBtn;
    const mutators = [];
    function paint() {
      for (const control of mutators) control.disabled = Boolean(edit.pending);
      if (saveBtn) saveBtn.disabled ||= conflicted;
      actionStatus.textContent = edit.message || '';
    }
    const report = message => { edit.message = message; notify(); };
    const post = (name, fields = {}) => reqJson('/api/memory/' + name, {id: item.memory_id, ...fields});
    function mutation(label, name, fields, failure) {
      const button = action(label, () => runWrite(async () => {
        const res = await post(name, fields);
        report(res.ok ? res.data?.message || '' : res.data?.error || failure);
        if (res.ok) await refresh();
      }));
      mutators.push(button);
      return button;
    }
    async function runWrite(fn) {
      if (edit.pending) return;
      edit.pending = true;
      report('正在更新记忆…');
      try { await fn(); }
      catch (err) { report(err?.message || '修改失败，请重试。'); }
      finally {
        edit.pending = false;
        notify();
      }
    }
    function deleteButton(retry = false) {
      const button = action(retry ? '重试彻底删除' : '删除', () => {
        if (edit.pending || (!retry && !window.confirm(`确定要删除记忆「${item.title}」吗？（正文和历史版本将一并删除）`))) return;
        return runWrite(async () => {
          const res = await post('delete');
          if (res.ok) await deleted();
          else {
            report(res.data?.error || '删除失败或已被保护。');
            if (!retry) await refresh();
          }
        });
      }, 'sm danger');
      mutators.push(button);
      return button;
    }
    if (item.delete_pending || (!item.archived && !['dynamic', 'permanent'].includes(item.bucket))) {
      const hint = item.confirmed_delete ? '删除已确认，尚未擦除完成。'
        : item.delete_pending ? '等待删除审批，暂不可编辑。' : '这条记忆仅供查看。';
      readerPane.append(el('p', 'muted', hint), el('div', 'reader-prose', serverBody));
      if (item.confirmed_delete) readerPane.append(deleteButton(true), actionStatus);
      paint();
      return paint;
    }
    const labels = [['title', '标题'], ['why_remembered', '为什么记住'], ['content', '正文']];
    const original = {title: item.title ?? '', why_remembered: item.why ?? '', content: serverBody};
    const fields = Object.fromEntries(labels.map(([key, label]) => {
      const field = el(key === 'title' ? 'input' : 'textarea', key === 'content' ? '' : 'veil-input');
      field.setAttribute('aria-label', key === 'why_remembered' ? label : '记忆' + label);
      field.style.width = '100%';
      if (key === 'content') field.rows = 8;
      return [key, field];
    }));
    for (const [key, field] of Object.entries(fields)) {
      field.value = original[key];
      original[key] = field.value; // Compare with the text the browser actually presents.
      if (draft?.changes[key] != null) field.value = draft.changes[key];
      field.addEventListener('input', () => {
        const prior = edit.draft;
        const edited = { ...prior?.changes };
        if (field.value === original[key] && (!prior || prior.base === revision)) delete edited[key];
        else edited[key] = field.value;
        if (Object.keys(edited).length) {
          edit.draft = {base: prior?.base ?? revision, changes: edited};
        } else delete edit.draft;
      });
    }

    const changed = draft => Object.fromEntries(Object.entries(draft?.changes || {})
      .filter(([key, value]) => value !== original[key]));
    const draftArea = el('div', '');
    if (draft !== undefined) {
      const box = el('div', 'veil-subpanel');
      box.append(el('p', '', '你有未保存的草稿（基于旧版本）。服务器上的最新版本如下，核对后再决定保存或丢弃。'));
      box.append(el('pre', 'diff-box', serverBody || '（服务器版本为空）'));
      box.append(action('丢弃我的草稿，改用服务器版本', () => {
        delete edit.draft;
        reopen();
      }));
      if (conflicted) box.append(action('已核对新版，继续编辑草稿', () => {
        const changes = changed(edit.draft);
        if (Object.keys(changes).length) edit.draft = {base: revision, changes};
        else delete edit.draft;
        reopen();
      }));
      draftArea.append(box);
    }
    const actions = el('div', 'workspace-links');
    saveBtn = btn('保存修改', 'sm primary');
    mutators.push(saveBtn);
    const verBtn = btn('查看历史版本', 'sm');

    const extraArea = el('div', '');

    saveBtn.addEventListener('click', () => runWrite(async () => {
      const submittedDraft = edit.draft;
      const changes = changed(submittedDraft);
      if (!Object.keys(changes).length) {
        report('没有需要保存的修改。');
        return;
      }
      const res = await post('edit', { changes, expected_sha256: submittedDraft.base });
      if (res.status === 409) {
        report('版本冲突 (409)：后台已更新了记忆。你的草稿仍保留，点「刷新全库」可对照服务器新版本再决定。');
        return;
      }
      if (!res.ok) {
        report(res.data?.error || '保存失败。');
        return;
      }
      if (edit.draft === submittedDraft) delete edit.draft;
      report('保存成功。');
      await refresh();
    }));

    verBtn.addEventListener('click', async () => {
      verBtn.disabled = true;
      try {
        const res = await post('versions');
        extraArea.replaceChildren();
        if (!res.ok) {
          extraArea.append(el('p', '', res.data?.error || '版本读取失败。'));
          return;
        }
        // Discard buttons from the prior version listing, including their detached nodes.
        mutators.length = fixedControls;
        const versions = res.data?.versions || [];
        if (!versions.length) {
          extraArea.append(el('p', '', '暂无历史版本快照。'));
          return;
        }
        for (const v of versions) {
          const entry = el('div', 'flat-entry');
          entry.append(el('strong', '', `${formatTime(v.time)} · ${v.reason || '编辑'}`));
          if (v.diff) entry.append(buildReadableDiffNode(v.diff, v.body, serverBody));
          if (v.restorable === false) {
            entry.append(el('p', 'muted', '只保留了旧检索摘要，不能覆盖完整记忆。'));
          } else {
            const restore = mutation('恢复成这个版本', 'restore-version',
              {index: v.index, expected_sha256: revision}, '恢复失败，请稍后重试。');
            paint();
            entry.append(restore);
          }
          entry.append(el('div', 'reader-prose', v.body || ''));
          extraArea.append(entry);
        }
      } catch (err) {
        extraArea.replaceChildren(el('p', '', err?.message || '版本读取失败。'));
      } finally {
        verBtn.disabled = false;
      }
    });

    const archBtn = mutation(item.archived ? '恢复到活跃记忆' : '移入归档', item.archived ? 'unarchive' : 'archive',
      {}, '归档状态切换失败。');
    const delBtn = deleteButton();

    actions.append(saveBtn, verBtn, archBtn, delBtn,
      mutation(item.locked ? '解锁' : '锁定（他不能改）', 'lock', {locked: !item.locked}, '锁定状态未保存，请重试。'));
    if (item.peter_after_lan) actions.append(mutation('他又改了你改过的内容 · 知道了', 'seen', {}, '确认未保存，请重试。'));
    const fixedControls = mutators.length;
    paint();
    if (item.event?.event_id) actions.append(action(`关联事件：${item.event.title}`,
      () => window.veilWorkspace?.openEvent(item.event.event_id)));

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
    const editFields = group('div', 'stack-sm', ...labels.map(([key, label]) =>
      group('label', 'stack-sm', el('span', 'muted', label), fields[key])));
    readerPane.append(editFields, draftArea, actions, actionStatus, extraArea, raw);
    return paint;
  }

  function createMemoryLibraryController() {
    let active = false;
    let addon, listPane, readerPane, statsLabel, pageStatus, prevBtn, nextBtn;
    let qInput, statusSel, kindSel, sortSel;
    const state = { selectedId: null, explicit: false, detailSeq: 0 };
    const edits = new Map(); // Draft, write in flight and receipt belong to one card, never its detached DOM.
    let paintCurrent;

    function showItem(item) {
      state.selectedId = item.memory_id;
      syncSelection(item.memory_id);
      readerPane.replaceChildren();
      const id = item.memory_id;
      if (!edits.has(id)) edits.set(id, {});
      paintCurrent = renderMemoryDetail(item, readerPane, edits.get(id), {
        reopen: () => showItem(item), refresh: () => refreshMemory(id),
        notify: () => { if (state.selectedId === id) paintCurrent?.(); },
        deleted: () => {
          edits.delete(id);
          if (state.selectedId === id) {
            state.detailSeq += 1;
            state.explicit = false;
            state.selectedId = null;
            paintCurrent = null;
            readerPane.replaceChildren(renderEmptyState('在左侧选择一条记忆', '这条记忆已删除。'));
          }
          return loadLibrary();
        },
      });
    }

    function selectFromList(item) {
      state.detailSeq += 1;
      state.explicit = false;
      showItem(item);
    }

    async function openById(memId) {
      if (!memId) return;
      const seq = ++state.detailSeq;
      state.explicit = true;
      state.selectedId = null;
      syncSelection(null);
      readerPane.replaceChildren(el('p', 'muted', '正在读取记忆…'));
      const qs = new URLSearchParams({ id: String(memId) });
      const { ok, data } = await reqJson(`/api/memory/library?${qs}`);
      if (seq !== state.detailSeq) return;
      const item = ok && data?.items?.[0];
      if (!item) {
        readerPane.replaceChildren(renderEmptyState(
          data?.error || '暂时无法读取这条记忆', '可以重试或在列表选择另一条。'));
        return;
      }
      showItem(item);
    }

    async function refreshMemory(id) {
      if (state.selectedId === id && state.explicit) await openById(id);
      await loadLibrary(id);
    }

    const listState = { offset: 0, limit: 30, listSeq: 0, requested: false };

    function syncSelection(selectedId) {
      if (!listPane) return;
      for (const node of listPane.querySelectorAll('.index-item')) {
        node.setAttribute('aria-current', String(Boolean(selectedId) && node.dataset.memId === selectedId));
      }
    }

    async function loadLibrary(focusId, resetExplicit = false) {
      if (!active) return;
      if (resetExplicit) { state.explicit = false; state.detailSeq += 1; }
      const seq = ++listState.listSeq;
      listState.requested = true;
      const detailAtStart = state.detailSeq;
      const qs = new URLSearchParams({
        q: qInput.value.trim(),
        status: statusSel.value,
        kind: kindSel.value,
        sort: sortSel.value,
        offset: String(listState.offset),
        limit: String(listState.limit),
      });
      const { ok, data } = await reqJson(`/api/memory/library?${qs}`);
      if (seq !== listState.listSeq || !active) return;
      if (!ok || !data) {
        listState.requested = false;
        listPane.replaceChildren(el('p', '', '暂时无法加载全量记忆库。'));
        return;
      }
      const {items = [], filtered = 0} = data;
      statsLabel.textContent = `总计 ${data.total ?? 0} 条，当前筛选命中 ${filtered} 条`;
      pageStatus.textContent = `第 ${Math.floor(listState.offset / listState.limit) + 1} 页 · 共 ${Math.max(1, Math.ceil(filtered / listState.limit))} 页`;
      prevBtn.disabled = listState.offset <= 0;
      nextBtn.disabled = listState.offset + listState.limit >= filtered;

      const updateReader = detailAtStart === state.detailSeq && !state.explicit;
      const canChangeSelection = updateReader
        && (!focusId || focusId === state.selectedId);
      listPane.replaceChildren();
      if (!items.length) {
        if (canChangeSelection) {
          state.selectedId = null;
          readerPane.replaceChildren(renderEmptyState('无匹配记忆', '旧记忆的操作已收起。'));
        }
        listPane.append(renderEmptyState('无匹配记忆', '请放宽搜索词或筛选状态。'));
        return;
      }
      if (canChangeSelection && !items.some(it => it.memory_id === state.selectedId)) {
        state.selectedId = items[0].memory_id;
      }
      for (const item of items) {
        const card = indexEntry(item.title, item.updated_at, item.body || item.why || '',
          item.memory_id === state.selectedId, () => selectFromList(item));
        card.dataset.memId = item.memory_id;
        const tags = el('div', 'index-tags');
        tags.append(pill(labelMemoryType(item.kind)));
        if (item.pinned) tags.append(pill('置顶', 'gold'));
        if (item.recalled) tags.append(pill(`召回 ${item.recalled}`));
        if (item.event?.title) tags.append(pill('关联事件', 'rose'));
        card.append(tags);
        listPane.append(card);
        if (updateReader && state.selectedId === item.memory_id) showItem(item);
      }
    }

    function mount(load = true) {
      const view = document.getElementById('memory-view');
      if (!view) return;
      if (addon) {
        const reentering = !active;
        active = true;
        if (load && (reentering || !listState.requested)) {
          loadLibrary(undefined, reentering);
        }
        return;
      }
      active = true;

      addon = el('section', 'brain-library-shell');
      addon.id = 'brain-library-addon';

      statsLabel = el('small', '', '支持关键词检索、状态筛选、历史版本对比与安全编辑');
      const head = group('div', 'veil-card-head', group('div', '', el('h3', '', '记忆档案库'), statsLabel),
        action('刷新全库', () => loadLibrary(undefined, true), 'sm primary'));
      function loadPage(offset) {
        listState.offset = Math.max(0, offset);
        return loadLibrary(undefined, true);
      }
      qInput = document.createElement('input');
      qInput.type = 'search';
      qInput.placeholder = '搜索标题、正文、为什么记住或 ID…';
      qInput.style.minWidth = '210px';
      qInput.style.flex = '1';

      statusSel = selectOptions([['active', '状态: 活跃'], ['archived', '状态: 已归档'], ['locked', '状态: 已锁定'], ['pending_vector', '状态: 待补向量'], ['all', '状态: 全部']]);
      kindSel = selectOptions([['all', '类型: 全部'], ['pinned', '仅置顶'], ['event_link', '关联事件'], ['fragment', '短碎片']]);
      sortSel = selectOptions([['updated', '排序: 最近更新'], ['recalled', '排序: 召回频次'], ['importance', '排序: 重要度'], ['created', '排序: 创建时间']]);
      const filterBar = group('div', 'filter-bar', qInput, statusSel, kindSel, sortSel);
      for (const ctrl of [statusSel, kindSel, sortSel]) ctrl.addEventListener('change', () => loadPage(0));
      qInput.addEventListener('keydown', e => { if (e.key === 'Enter') loadPage(0); });

      listPane = el('div', 'index-pane');
      readerPane = group('div', 'veil-card reader-pane', renderEmptyState('在左侧选择一条记忆', '可查看为什么记住、来源事件、版本 Diff，或进行安全编辑与归档。'));
      const split = group('div', 'split-reader', listPane, readerPane);

      prevBtn = action('上一页', () => loadPage(listState.offset - listState.limit));
      nextBtn = action('下一页', () => loadPage(listState.offset + listState.limit));
      pageStatus = el('small');
      addon.append(head, filterBar, split, group('div', 'workspace-links', prevBtn, pageStatus, nextBtn));
      view.append(addon);
      if (load) loadLibrary();
    }

    function openMemoryById(memId) {
      mount(false);
      if (!addon) return;
      addon.scrollIntoView({ behavior: 'smooth', block: 'start' });
      openById(memId);
    }

    function leave() {
      if (!addon) return;
      active = false;
      listState.listSeq += 1;
      listState.requested = false;
      state.explicit = false;
      state.detailSeq += 1;
    }

    return { mount, openMemoryById, leave };
  }

  const memoryLibrary = createMemoryLibraryController();

  return {
    renderEventsWorkspace,
    renderCognitionWorkspace,
    buildConsolidationPanel,
    memoryLibrary,
  };
};
