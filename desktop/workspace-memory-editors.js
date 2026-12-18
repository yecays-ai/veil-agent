'use strict';
// Event stories and cognition views with user editing controls.
window.createVeilMemoryEditors = function ({
  el, pill, btn, formatTime, renderEmptyState, reqJson, buildLineDiffNode,
  buildReadableDiffNode, labelMemoryType, shortSha, getReq, setReq,
}) {
  let eventsRenderSeq = 0;
  const cognitionDrafts = new WeakMap();
  const leaveEventsWorkspace = () => { eventsRenderSeq += 1; };

  function buildConsolidationPanel(req, data, refresh) {
    const initial = { ...(data.settings || {}) };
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
    const actions = el('div', 'workspace-links');
    const runBtn = btn('立即运行一次巩固', 'sm');
    const viewBtn = btn('查看巩固结果与演化', 'sm');
    const budgetBtn = btn('去预算页编辑巩固设置', 'sm');
    const statusLine = el('small', 'muted', '');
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
      refresh();
    });
    viewBtn.addEventListener('click', () => window.veilWorkspace?.go('brain-cognition'));
    budgetBtn.addEventListener('click', () => window.veilWorkspace?.go('workspace-budget'));
    actions.append(runBtn, viewBtn, budgetBtn);
    sub.append(head, summaryLine, actions, statusLine);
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

  async function renderEventsWorkspace(host, req, focusEventId = null) {
    const renderSeq = ++eventsRenderSeq;
    host.querySelector('.events-load-status')?.remove();
    const loadStatus = el('div', 'events-load-status', '正在加载共同经历与事件故事…');
    host.prepend(loadStatus);
    const { ok, data } = await reqJson(req, '/api/memory/events');
    if (renderSeq !== eventsRenderSeq) return;  // a newer navigation already owns the view
    if (!ok) {
      // 读不到 ≠ 没有：给出可重试的失败态，不渲染“暂无事件故事”。
      const retry = btn('重试', 'sm');
      retry.addEventListener('click', () => renderEventsWorkspace(host, req, focusEventId));
      loadStatus.replaceChildren(el('p', 'muted', '暂时无法读取共同经历，已加载的内容保留。'), retry);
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
    filterInput.style.marginBottom = '10px';
    filterInput.style.width = 'min(360px, 100%)';

    const split = el('div', 'split-reader');
    const listPane = el('div', 'index-pane');
    const readerPane = el('article', 'veil-card reader-pane');
    readerPane.append(renderEmptyState('在左侧选择一个事件', '查看完整故事脉络、时间阶段、关联记忆卡与事件整理操作。'));

    let selectedId = focusEventId || events[0]?.event_id || events[0]?.id;
    let detailSeq = 0;

    async function loadEventDetail(evId) {
      selectedId = evId;
      const seq = ++detailSeq;
      for (const n of listPane.querySelectorAll('.index-item')) {
        n.setAttribute('aria-current', String(n.dataset.evId === evId));
      }
      readerPane.replaceChildren(el('p', '', '正在读取事件详情…'));
      const res = await reqJson(req, `/api/memory/event?id=${encodeURIComponent(evId)}`);
      if (seq !== detailSeq) return;  // a newer selection already owns the pane
      if (!res.ok || !res.data) {
        readerPane.replaceChildren(el('p', '', '读取事件详情失败。'));
        return;
      }
      const ev = res.data.event || res.data;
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

      const stages = res.data.stages || ev.stages || [];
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

      const linked = res.data.linked_memories || ev.linked_memories || [];
      if (linked.length) {
        const linkCard = el('div', 'veil-card');
        linkCard.style.marginBottom = '12px';
        linkCard.append(el('h4', '', `关联记忆卡片 (${linked.length})`));
        const chipRow = el('div', 'workspace-links');
        for (const mem of linked) {
          const jump = btn(mem.title || mem.memory_id, 'sm');
          jump.addEventListener('click', () => window.veilWorkspace?.openMemory(mem.memory_id));
          chipRow.append(jump);
        }
        linkCard.append(chipRow);
        readerPane.append(linkCard);
      }

      if (stages.length) {
        const stHead = el('h4', '', `阶段与片段 (${stages.length})`);
        const picks = [];
        const tools = el('div', 'workspace-links');
        const target = el('select', 'veil-input');
        target.setAttribute('aria-label', '目标经历');
        const placeholder = el('option', '', '选择目标经历');
        placeholder.value = '';
        target.append(placeholder);
        for (const other of events) {
          const id = other.event_id || other.id;
          if (id === evId) continue;
          const option = el('option', '', other.title || id);
          option.value = id;
          target.append(option);
        }
        const splitBtn = btn('拆出所选阶段', 'sm');
        const moveBtn = btn('移到所选经历', 'sm');
        const status = el('small', 'muted');
        status.setAttribute('role', 'status');
        async function changeStages(move) {
          const ids = picks.filter(p => p.checked).map(p => p.value);
          if (move ? ids.length !== 1 || !target.value : !ids.length || ids.length >= stages.length) {
            status.textContent = move ? '勾选一个阶段并选择目标经历。' : '勾选要拆出的阶段，不能全部拆出。';
            return;
          }
          splitBtn.disabled = moveBtn.disabled = true;
          const result = await reqJson(req, move ? '/api/memory/event/move' : '/api/memory/event/split', {
            method: 'POST', headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify(move ? { id: ids[0], to: target.value } : { id: evId, stage_ids: ids }),
          });
          splitBtn.disabled = moveBtn.disabled = false;
          if (!result.ok) {
            status.textContent = result.data?.error || '操作失败，请刷新核对后重试。';
            return;
          }
          await renderEventsWorkspace(host, req, move ? target.value : result.data.event_id);
        }
        splitBtn.addEventListener('click', () => changeStages(false));
        moveBtn.addEventListener('click', () => changeStages(true));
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
        const history = el('details', 'tech-evidence');
        history.append(el('summary', '', `${label}（${rows.length}）`));
        for (const row of rows) history.append(el('small', 'muted', formatTime(row.at)), el('div', 'reader-prose', text(row)));
        readerPane.append(history);
      }
      if ((ev.related || []).length) {
        const related = el('div', 'workspace-links');
        for (const row of ev.related) {
          const jump = btn(row.title || row.event_id, 'sm');
          jump.addEventListener('click', () => loadEventDetail(row.event_id));
          related.append(jump);
        }
        readerPane.append(related);
      }
      const topSources = res.data.sources || ev.sources || [];
      const stageEvidences = [];
      for (const st of stages) {
        if (Array.isArray(st.evidence)) stageEvidences.push(...st.evidence);
      }
      const evSources = [...topSources, ...stageEvidences];
      const srcCard = el('div', 'veil-card');
      srcCard.style.marginTop = '12px';
      srcCard.append(el('h4', '', `原始来源与证据 (${evSources.length})`));
      if (evSources.length) {
        const ul = el('ul', 'model-list');
        for (const s of evSources) {
          const label = typeof s === 'string' ? s : (s.quote || s.text || s.summary || s.source_id || JSON.stringify(s));
          ul.append(el('li', '', label));
        }
        srcCard.append(ul);
      } else {
        srcCard.append(el('p', 'muted', '该事件暂无可追溯的原始聊天证据记录（历史迁移或整理阶段未附带原话引用）。'));
      }
      readerPane.append(srcCard);
    }

    function drawList(q = '') {
      const term = q.trim().toLowerCase();
      listPane.replaceChildren();
      for (const ev of events) {
        const evId = ev.event_id || ev.id;
        const title = ev.title || evId;
        if (term && !`${title} ${ev.summary || ''}`.toLowerCase().includes(term)) continue;
        const item = el('button', 'index-item');
        item.type = 'button';
        item.dataset.evId = evId;
        item.setAttribute('aria-current', String(evId === selectedId));
        item.append(
          el('div', 'index-item-top', ''),
          el('div', 'index-preview', ev.summary || ev.story || ''),
        );
        item.firstChild.append(el('strong', '', title), el('small', '', formatTime(ev.last_at || ev.first_at).slice(0, 10)));
        item.addEventListener('click', () => loadEventDetail(evId));
        listPane.append(item);
      }
    }

    filterInput.addEventListener('input', () => drawList(filterInput.value));
    drawList();
    split.append(listPane, readerPane);
    host.replaceChildren(filterInput, split);
    if (selectedId) await loadEventDetail(selectedId);
  }

  async function renderCognitionWorkspace(host, req) {
    host.replaceChildren(el('p', '', '正在加载关系底座与习得认知…'));
    const [pageRes, verRes, consRes] = await Promise.all([
      reqJson(req, '/api/peter-page'),
      reqJson(req, '/api/peter-page/versions'),
      reqJson(req, '/api/brain/consolidation'),
    ]);
    const learned = pageRes.data?.learned || {};
    if (!pageRes.ok) {
      const retry = btn('重试', 'sm');
      retry.addEventListener('click', () => renderCognitionWorkspace(host, req));
      host.replaceChildren(renderEmptyState('无法读取认知记录', pageRes.data?.error || '请确认后端正常运行。'), retry);
      return;
    }
    const drafts = cognitionDrafts.get(host) || new Map();
    cognitionDrafts.set(host, drafts);
    const versions = verRes.data?.items || verRes.data?.versions || [];

    const utf8Bytes = str => new Blob([String(str || '')]).size;
    const relItems = (learned.relationship && learned.relationship.items) || [];
    const ongoingItems = (learned.ongoing && learned.ongoing.items) || [];
    const factsText = (learned.sections && learned.sections.facts && learned.sections.facts.text) || '';
    const growthText = (learned.sections && learned.sections.growth && learned.sections.growth.text) || '';

    const activeRel = relItems.filter(it => !it.stale && it.status !== 'outdated');
    const staleRel = relItems.filter(it => it.stale || it.status === 'outdated');
    const openOngoing = ongoingItems.filter(it => !['done', 'completed', 'closed', 'archived'].includes(it.status || 'active'));
    const closedOngoing = ongoingItems.filter(it => ['done', 'completed', 'closed', 'archived'].includes(it.status || 'active'));

    const usedBytes = learned.budgets?.used_bytes ?? learned.used_bytes ?? 0;
    const maxBytes = learned.budgets?.max_bytes ?? learned.max_bytes ?? 0;
    const pct = Math.min(100, Math.round((usedBytes / Math.max(1, maxBytes)) * 100));

    // Shared budget summary card
    const budgetCard = el('article', 'veil-card');
    const bHead = el('div', 'veil-card-head');
    bHead.append(el('h3', '', '关系底座与习得认知 · 四区独立预算'), pill(`${usedBytes} / ${maxBytes} B (${pct}%)`, pct > 90 ? 'warn' : 'good'));
    const meter = el('div', 'budget-meter');
    const fill = el('div');
    fill.style.width = `${pct}%`;
    fill.style.background = pct > 90 ? 'var(--bad, #c0392b)' : 'var(--veil-accent)';
    meter.append(fill);
    const bMeta = el('div', 'inline-controls');
    bMeta.append(el('span', 'muted', `最后更新：${formatTime(learned.updated_at || (learned.relationship && learned.relationship.updated_at)) || '未知'}`));
    const bSections = el('div', 'layer-list');
    for (const [key, label] of [['facts', '他记的你'], ['growth', '成长记录'], ['relationship', '关系底座'], ['ongoing', '进行中事项']]) {
      const budget = learned.budgets?.sections?.[key];
      if (!budget) continue;
      const row = el('div', 'layer-item');
      row.append(el('strong', '', label), el('small', '',
        `${budget.used_bytes} / ${budget.max_bytes} B${budget.degraded ? '（超限，待整理）' : ''}`));
      bSections.append(row);
    }
    budgetCard.append(bHead, meter, bSections, bMeta);

    const grid = el('div', 'cognition-grid');

    // Relationship Base
    const isRelInjectable = it => (
      it.status === 'confirmed'
      && !it.prompt_vetoed
      && it.evidence_state !== 'rebutted'
    );
    const confirmedInjectableRel = activeRel.filter(isRelInjectable);
    const degradedOrUncertainRel = activeRel.filter(it => !isRelInjectable(it));
    const relSummaryText = !activeRel.length
      ? '0 条有效'
      : (degradedOrUncertainRel.length
        ? `${activeRel.length} 条已存储 · ${confirmedInjectableRel.length} 条可注入 · ${degradedOrUncertainRel.length} 条未确认/已降级`
        : `${confirmedInjectableRel.length} 条已确认可注入`);

    const relCard = el('article', 'veil-card');
    relCard.append(el('div', 'veil-card-head'));
    relCard.firstChild.append(
      el('h3', '', '关系底座'),
      pill(relSummaryText, confirmedInjectableRel.length ? 'good' : (activeRel.length ? 'warn' : '')),
    );
    const openRelationship = btn('编辑关系', 'sm');
    openRelationship.addEventListener('click', () => window.veilWorkspace.go('peter'));
    relCard.append(openRelationship);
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
        const evDet = el('details');
        evDet.append(el('summary', '', `查看证据 (${(it.sources || []).length})`));
        if (it.sources?.length) {
          evDet.append(el('small', 'muted', `证据引用：${it.sources.join('、')}`));
        } else {
          evDet.append(el('small', 'muted', '暂无绑定证据引用（角色自述或早期记录）。'));
        }
        row.append(evDet);

        list.append(row);
      }
      relCard.append(list);
    }
    if (staleRel.length) {
      const det = el('details');
      det.append(el('summary', '', `历史/过时关系记录 (${staleRel.length})`));
      for (const it of staleRel) {
        const sRow = el('div', 'layer-item');
        sRow.append(el('p', 'muted', it.text || ''));
        det.append(sRow);
      }
      relCard.append(det);
    }

    function sectionCard(key, title) {
      const section = learned.available === false ? null : learned.sections?.[key];
      const card = el('article', 'veil-card');
      const head = el('div', 'veil-card-head');
      const status = el('small', 'muted');
      status.setAttribute('aria-live', 'polite');
      status.dataset.cognitionSection = key;
      const control = btn('编辑', 'sm');
      head.append(el('h3', '', title), pill(`${utf8Bytes(section?.text)} B`), control);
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
          save.disabled = cancel.disabled = input.readOnly = true;
          const res = await reqJson(req, '/api/peter-page', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ action: 'save_learned', section: key, text: input.value,
              expected_updated_at: draft.updated }),
          });
          if (!res.ok) {
            status.textContent = `保存失败：${res.data?.error || '请重试'}`;
            save.disabled = cancel.disabled = input.readOnly = false;
            return;
          }
          drafts.delete(key);
          await renderCognitionWorkspace(host, req);
          const receipt = host.querySelector(`[data-cognition-section="${key}"]`);
          if (receipt) receipt.textContent = '已保存';
        });
        if (focus) input.focus();
      }
      control.addEventListener('click', () => edit(true));
      if (section && drafts.has(key)) edit(false);
      return card;
    }
    const factsCard = sectionCard('facts', '他记的你');

    // Ongoing
    const ongoingCard = el('article', 'veil-card');
    ongoingCard.append(el('div', 'veil-card-head'));
    ongoingCard.firstChild.append(el('h3', '', '进行中事项'), pill(`${openOngoing.length} 项`));
    if (!openOngoing.length) {
      ongoingCard.append(el('p', 'muted', '暂无进行中事项。'));
    } else {
      const list = el('div', 'stack-sm');
      for (const it of openOngoing) {
        const row = el('div', 'layer-item');
        row.append(el('div', 'reader-prose', it.text || ''));
        list.append(row);
      }
      ongoingCard.append(list);
    }
    if (closedOngoing.length) {
      const det = el('details');
      det.append(el('summary', '', `已结束事项 (${closedOngoing.length})`));
      for (const it of closedOngoing) det.append(el('p', 'muted', it.text || ''));
      ongoingCard.append(det);
    }

    grid.append(relCard, factsCard, ongoingCard, sectionCard('growth', '成长记录'));

    // P6-S6-3: Consolidation results, evidence provenance, cognitive evolution & historical experience candidates.
    const consNodes = [];
    const consData = consRes.ok && consRes.data?.available ? consRes.data : null;
    if (consData) {
      const eff = consData.effective || {};
      const budget = consData.budget || {};
      const consCard = el('article', 'veil-card');
      const cHead = el('div', 'veil-card-head');
      cHead.append(
        el('h3', '', '后台认知巩固结果与演化记录'),
        pill(eff.status_text || '已关闭', eff.code === 'active' ? 'good' : ''),
      );
      consCard.append(
        cHead,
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
      const p7Card = el('article', 'veil-card');
      const p7Head = el('div', 'veil-card-head');
      p7Head.append(el('h3', '', '历史情境经验'), pill(`${p7Items.length} 条`, ''));
      p7Card.append(p7Head);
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
            const res = await reqJson(req, `/api/brain/consolidation?experience_page=${next}&experience_limit=${paging.limit || 100}`);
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
    const techCard = el('article', 'veil-card');
    const techDet = el('details');
    techDet.append(el('summary', '', `认知版本历史 (${versions.length}) 与技术结构`));
    if (versions.length) {
      for (const v of versions) {
        const vDet = el('details', 'layer-item');
        const summaryText = `${formatTime(v.time)} · ${v.reason || v.tool || v.action || '自动更新'}`;
        vDet.append(el('summary', '', summaryText));
        if (v.tool) vDet.append(el('small', 'muted', `触发工具：${v.tool}`));
        if (v.diff) {
          vDet.append(buildLineDiffNode(v.diff));
        } else if (v.before_text || v.after_text) {
          const pre = el('pre', 'diff-box', v.after_text || v.before_text || '');
          vDet.append(pre);
        } else {
          vDet.append(el('p', 'muted', '该历史版本未记录文本差异。'));
        }
        techDet.append(vDet);
      }
    } else {
      techDet.append(el('p', 'muted', '暂无认知版本变更记录。'));
    }
    techCard.append(techDet);

    host.replaceChildren(budgetCard, grid, ...consNodes, techCard);
  }

  function renderMemoryDetail(item, {readerPane, state, drafts, writes, loadLibrary, refreshMemory, openDetail}) {
    const req = () => getReq();
    const badgeRow = el('div', 'index-tags');
    badgeRow.append(pill(labelMemoryType(item.kind), 'rose'), pill(item.bucket === 'archive' ? '已归档' : (item.bucket === 'core' ? '核心' : '动态')));
    if (item.pinned) badgeRow.append(pill('置顶', 'gold'));
    if (item.locked) badgeRow.append(pill('锁定', 'warn'));
    if (item.archived) badgeRow.append(pill('已归档'));
    if (item.vector_state && item.vector_state !== 'ready') badgeRow.append(pill('待补索引', 'warn'));

    const title = el('h3', 'reader-title', item.title);
    const meta = el('div', 'reader-meta-grid');
    meta.append(
      el('span', '', `编号: ${item.memory_id}`),
      el('span', '', `重要度: ${item.importance ?? '—'} / 10`),
      el('span', '', `更新: ${formatTime(item.updated_at)}`),
      el('span', '', `召回: ${item.recalled ?? 0} 次`),
      el('span', '', `版本: ${item.version_count ?? 0}`),
      el('span', '', `校验: ${shortSha(item.sha256)}`),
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
    const revision = item.edit_revision || item.sha256 || '';
    const conflicted = Boolean(draft && draft.base !== revision);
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
      field.value = draft?.changes[key] ?? original[key];
      field.addEventListener('input', () => {
        const prior = drafts.get(item.memory_id);
        const edited = { ...prior?.changes };
        if (field.value === original[key] && (!prior || prior.base === revision)) delete edited[key];
        else edited[key] = field.value;
        if (Object.keys(edited).length) {
          drafts.set(item.memory_id, { base: prior?.base ?? revision, changes: edited });
        } else drafts.delete(item.memory_id);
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
      if (conflicted) {
        const rebase = btn('已核对新版，继续编辑草稿', 'sm');
        rebase.addEventListener('click', () => {
          const current = drafts.get(item.memory_id);
          if (current) drafts.set(item.memory_id, { ...current, base: revision });
          openDetail(item);
        });
        box.append(rebase);
      }
      draftArea.append(box);
    }
    const actions = el('div', 'workspace-links');
    const saveBtn = btn('保存修改', 'sm primary');
    const verBtn = btn('查看历史版本', 'sm');
    const archBtn = btn(item.archived ? '恢复到活跃记忆' : '移入归档', 'sm');
    const delBtn = btn('删除', 'sm danger');

    const extraArea = el('div', '');
    const write = writes.get(item.memory_id) || { pending: false, message: '', paint: null };
    const mutators = [saveBtn, archBtn, delBtn];
    write.paint = () => {
      for (const control of mutators) control.disabled = write.pending;
      saveBtn.disabled ||= conflicted;
      actionStatus.textContent = write.message;
    };
    const report = message => {
      write.message = message;
      write.paint();
    };
    async function runWrite(fn) {
      if (write.pending) return;
      writes.set(item.memory_id, write);
      write.pending = true;
      report('正在更新记忆…');
      try { await fn(); }
      catch (err) { report(err?.message || '修改失败，请重试。'); }
      finally {
        write.pending = false;
        write.paint();
      }
    }

    saveBtn.addEventListener('click', () => runWrite(async () => {
      const submittedDraft = drafts.get(item.memory_id);
      const changes = Object.fromEntries(Object.entries(submittedDraft?.changes || {})
        .filter(([key, value]) => value !== original[key]));
      if (!Object.keys(changes).length) {
        report('没有需要保存的修改。');
        return;
      }
      report('正在校验 SHA-256 并保存…');
      try {
        const res = await reqJson(req(), '/api/memory/edit', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({
            id: item.memory_id,
            changes,
            expected_sha256: submittedDraft.base,
          }),
        });
        if (res.status === 409) {
          report('并发冲突 (409)：后台已更新过此记忆。你的草稿仍保留，点击“刷新全库”可对照服务器最新版本后再决定。');
          return;
        }
        if (!res.ok) {
          report(res.data?.error || '保存失败。');
          return;
        }
        // If the user kept typing while the request was in flight, that newer draft is theirs.
        if (drafts.get(item.memory_id) === submittedDraft) drafts.delete(item.memory_id);
        report('保存成功！');
        await refreshMemory(item.memory_id);
      } catch (err) {
        report(err?.message || '保存失败，草稿仍保留。');
      }
    }));

    verBtn.addEventListener('click', async () => {
      verBtn.disabled = true;
      try {
        const res = await reqJson(req(), '/api/memory/versions', {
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
          mutators.push(restore);
          write.paint();
          restore.addEventListener('click', () => runWrite(async () => {
            const result = await reqJson(req(), '/api/memory/restore-version', {
              method: 'POST', headers: { 'Content-Type': 'application/json' },
              body: JSON.stringify({ id: item.memory_id, index: v.index,
                                     expected_sha256: item.edit_revision || item.sha256 || '' }),
            });
            if (result.ok) { report(''); await refreshMemory(item.memory_id); }
            else report(result.data?.error || '恢复失败，请稍后重试。');
          }));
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

    archBtn.addEventListener('click', () => runWrite(async () => {
      try {
        const res = await reqJson(req(), item.archived ? '/api/memory/unarchive' : '/api/memory/archive', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ id: item.memory_id }),
        });
        if (!res.ok) {
          report(res.data?.error || '归档状态切换失败。');
          return;
        }
        report(res.data?.message || '');
        await refreshMemory(item.memory_id);
      } catch (err) {
        report(err?.message || '归档状态切换失败。');
      }
    }));

    delBtn.addEventListener('click', () => runWrite(async () => {
      if (!window.confirm(`确定要删除记忆「${item.title}」吗？（删除前会自动保留版本备份）`)) return;
      const res = await reqJson(req(), '/api/memory/delete', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ id: item.memory_id }),
      });
      if (res.ok) {
        if (state.selectedId === item.memory_id) {
          state.detailSeq += 1;
          state.explicit = false;
          state.selectedId = null;
          readerPane.replaceChildren(renderEmptyState('在左侧选择一条记忆', '这条记忆已删除。'));
        }
        await loadLibrary();
      } else {
        report(res.data?.error || '删除失败或已被保护。');
      }
    }));

    actions.append(saveBtn, verBtn, archBtn, delBtn);
    const lockBtn = btn(item.locked ? '解锁' : '锁定（他不能改）', 'sm');
    lockBtn.addEventListener('click', () => runWrite(async () => {
      const result = await reqJson(req(), '/api/memory/lock', {
        method: 'POST', headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ id: item.memory_id, locked: !item.locked }),
      });
      if (result.ok) { report(''); await refreshMemory(item.memory_id); }
      else report(result.data?.error || '锁定状态未保存，请重试。');
    }));
    mutators.push(lockBtn);
    actions.append(lockBtn);
    if (item.peter_after_lan) {
      const seenBtn = btn('他又改了你改过的内容 · 知道了', 'sm');
      seenBtn.addEventListener('click', () => runWrite(async () => {
        const result = await reqJson(req(), '/api/memory/seen', {
          method: 'POST', headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ id: item.memory_id }),
        });
        if (result.ok) { report(''); await refreshMemory(item.memory_id); }
        else report(result.data?.error || '确认未保存，请重试。');
      }));
      mutators.push(seenBtn);
      actions.append(seenBtn);
    }

    write.paint();
    if (item.event?.event_id) {
      const evJump = btn(`关联事件：${item.event.title}`, 'sm');
      evJump.addEventListener('click', () => window.veilWorkspace?.openEvent(item.event.event_id));
      actions.append(evJump);
    }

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
    readerPane.append(editFields, draftArea, actions, actionStatus, extraArea, raw);
  }

  function createMemoryDetailController({readerPane, syncSelection, loadLibrary}) {
    const state = { selectedId: null, explicit: false, detailSeq: 0 };
    const drafts = new Map();
    const writes = new Map();

    function showItem(item) {
      state.selectedId = item.memory_id;
      syncSelection(item.memory_id);
      readerPane.replaceChildren();
      renderMemoryDetail(item, {
        readerPane,
        state,
        drafts,
        writes,
        loadLibrary,
        refreshMemory,
        openDetail: showItem,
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
      const { ok, data } = await reqJson(getReq(), `/api/memory/library?${qs}`);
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
      if (state.selectedId !== id) return;
      if (state.explicit) await openById(id);
      await loadLibrary(id);
    }

    function clear(title, subtitle) {
      state.selectedId = null;
      syncSelection(null);
      readerPane.replaceChildren(renderEmptyState(title, subtitle));
    }

    function resetForList() {
      state.explicit = false;
      state.detailSeq += 1;
    }

    function leave() {
      state.explicit = false;
      state.detailSeq += 1;
    }

    return {
      state,
      showItem,
      selectFromList,
      openById,
      clear,
      resetForList,
      leave,
    };
  }

  function createMemoryLibraryController() {
    let mounted = false;
    let active = false;
    let addon = null;
    let listPane = null;
    let readerPane = null;
    let statsLabel = null;
    let pageStatus = null;
    let prevBtn = null;
    let nextBtn = null;
    let qInput = null;
    let statusSel = null;
    let kindSel = null;
    let sortSel = null;
    let detail = null;
    const listState = { offset: 0, limit: 30, items: [], filtered: 0, listSeq: 0, valid: false, loading: false };

    function syncSelection(selectedId) {
      if (!listPane) return;
      for (const node of listPane.querySelectorAll('.index-item')) {
        node.setAttribute('aria-current', String(Boolean(selectedId) && node.dataset.memId === selectedId));
      }
    }

    async function loadLibrary(focusId, resetExplicit = false) {
      if (!mounted || !active) return;
      if (resetExplicit) detail.resetForList();
      if (focusId && detail.state.selectedId !== focusId) return;
      const seq = ++listState.listSeq;
      listState.loading = true;
      listState.valid = false;
      const detailAtStart = detail.state.detailSeq;
      const qs = new URLSearchParams({
        q: qInput.value.trim(),
        status: statusSel.value,
        kind: kindSel.value,
        sort: sortSel.value,
        offset: String(listState.offset),
        limit: String(listState.limit),
      });
      const { ok, data } = await reqJson(getReq(), `/api/memory/library?${qs}`);
      if (seq !== listState.listSeq || !active) return;
      listState.loading = false;
      if (!ok || !data) {
        listPane.replaceChildren(el('p', '', '暂时无法加载全量记忆库。'));
        return;
      }
      listState.valid = true;
      listState.items = data.items || [];
      listState.filtered = data.filtered || 0;
      statsLabel.textContent = `总计 ${data.total ?? 0} 条，当前筛选命中 ${listState.filtered} 条`;
      pageStatus.textContent = `第 ${Math.floor(listState.offset / listState.limit) + 1} 页 · 共 ${Math.max(1, Math.ceil(listState.filtered / listState.limit))} 页`;
      prevBtn.disabled = listState.offset <= 0;
      nextBtn.disabled = listState.offset + listState.limit >= listState.filtered;

      const updateReader = detailAtStart === detail.state.detailSeq && !detail.state.explicit;
      listPane.replaceChildren();
      if (!listState.items.length) {
        if (updateReader) detail.clear('无匹配记忆', '旧记忆的操作已收起。');
        listPane.append(renderEmptyState('无匹配记忆', '请放宽搜索词或筛选状态。'));
        return;
      }
      if (updateReader && !listState.items.some(it => it.memory_id === detail.state.selectedId)) {
        detail.state.selectedId = listState.items[0].memory_id;
      }
      for (const item of listState.items) {
        const card = el('button', 'index-item');
        card.type = 'button';
        card.dataset.memId = item.memory_id;
        card.setAttribute('aria-current', String(item.memory_id === detail.state.selectedId));
        const top = el('div', 'index-item-top');
        top.append(el('strong', '', item.title), el('small', '', formatTime(item.updated_at).slice(0, 10)));
        const tags = el('div', 'index-tags');
        tags.append(pill(labelMemoryType(item.kind)));
        if (item.pinned) tags.append(pill('置顶', 'gold'));
        if (item.recalled) tags.append(pill(`召回 ${item.recalled}`));
        if (item.event?.title) tags.append(pill('关联事件', 'rose'));
        card.append(top, el('div', 'index-preview', item.body || item.why || ''), tags);
        card.addEventListener('click', () => detail.selectFromList(item));
        listPane.append(card);
        if (updateReader && detail.state.selectedId === item.memory_id) detail.showItem(item);
      }
    }

    function mount(req, load = true) {
      setReq(req);
      const view = document.getElementById('memory-view');
      if (!view) return;
      if (mounted) {
        const reentering = !active;
        active = true;
        if (load && (reentering || !listState.valid && !listState.loading)) {
          loadLibrary(undefined, reentering);
        }
        return;
      }
      mounted = true;
      active = true;

      addon = el('section', 'brain-library-shell');
      addon.id = 'brain-library-addon';

      const head = el('div', 'veil-card-head');
      const titleWrap = el('div');
      titleWrap.append(el('h3', '', '记忆档案库'));
      statsLabel = el('small', '', '支持关键词检索、状态筛选、历史版本对比与安全编辑');
      titleWrap.append(statsLabel);
      const refreshBtn = btn('刷新全库', 'sm primary');
      head.append(titleWrap, refreshBtn);

      const filterBar = el('div', 'filter-bar');
      qInput = document.createElement('input');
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
      statusSel = mkSelect([['active', '状态: 活跃'], ['archived', '状态: 已归档'], ['locked', '状态: 已锁定'], ['pending_vector', '状态: 待补向量'], ['all', '状态: 全部']]);
      kindSel = mkSelect([['all', '类型: 全部'], ['pinned', '仅置顶'], ['event_link', '关联事件'], ['fragment', '短碎片'], ['proposal', '有待重评建议']]);
      sortSel = mkSelect([['updated', '排序: 最近更新'], ['recalled', '排序: 召回频次'], ['importance', '排序: 重要度'], ['created', '排序: 创建时间']]);
      filterBar.append(qInput, statusSel, kindSel, sortSel);

      const split = el('div', 'split-reader');
      listPane = el('div', 'index-pane');
      readerPane = el('div', 'veil-card reader-pane');
      readerPane.append(renderEmptyState('在左侧选择一条记忆', '可查看为什么记住、来源事件、版本 Diff，或进行安全编辑与归档。'));

      const pager = el('div', 'workspace-links');
      prevBtn = btn('上一页', 'sm');
      nextBtn = btn('下一页', 'sm');
      pageStatus = el('small', '', '');
      pager.append(prevBtn, pageStatus, nextBtn);

      split.append(listPane, readerPane);
      addon.append(head, filterBar, split, pager);
      view.append(addon);

      detail = createMemoryDetailController({ readerPane, syncSelection, loadLibrary });

      refreshBtn.addEventListener('click', () => loadLibrary(undefined, true));
      for (const ctrl of [statusSel, kindSel, sortSel]) {
        ctrl.addEventListener('change', () => { listState.offset = 0; loadLibrary(undefined, true); });
      }
      qInput.addEventListener('keydown', e => {
        if (e.key === 'Enter') { listState.offset = 0; loadLibrary(undefined, true); }
      });
      prevBtn.addEventListener('click', () => { listState.offset = Math.max(0, listState.offset - listState.limit); loadLibrary(undefined, true); });
      nextBtn.addEventListener('click', () => { listState.offset += listState.limit; loadLibrary(undefined, true); });

      addon._loadLibrary = loadLibrary;
      addon._openMemoryById = memId => detail.openById(memId);
      if (load) loadLibrary();
    }

    function openMemoryById(memId, req) {
      mount(req, false);
      if (!mounted || !detail) return;
      addon?.scrollIntoView({ behavior: 'smooth', block: 'start' });
      detail.openById(memId);
    }

    function leave() {
      if (!mounted) return;
      active = false;
      listState.listSeq += 1;
      listState.loading = false;
      detail?.leave();
    }

    return { mount, openMemoryById, leave };
  }

  const memoryLibrary = createMemoryLibraryController();

  return {
    renderEventsWorkspace,
    leaveEventsWorkspace,
    renderCognitionWorkspace,
    buildConsolidationPanel,
    memoryLibrary,
    mountMemoryLibraryAddon: (req, load = true) => memoryLibrary.mount(req, load),
  };
};
