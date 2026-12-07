'use strict';
// Event stories and cognition views with user editing controls.
window.createVeilMemoryEditors = function ({
  el, pill, btn, formatTime, renderEmptyState, reqJson, buildLineDiffNode,
}) {
  let eventsRenderSeq = 0;
  const cognitionDrafts = new WeakMap();

  async function renderEventsWorkspace(host, req, focusEventId = null) {
    const renderSeq = ++eventsRenderSeq;
    host.replaceChildren(el('p', '', '正在加载共同经历与事件故事…'));
    const { ok, data } = await reqJson(req, '/api/memory/events');
    if (renderSeq !== eventsRenderSeq) return;  // a newer navigation already owns the view
    const events = data?.events || data?.items || [];
    if (!ok || !Array.isArray(events) || !events.length) {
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

    const usedBytes = (learned.budget && typeof learned.budget.used_bytes === 'number')
      ? learned.budget.used_bytes
      : (utf8Bytes(growthText) +
        utf8Bytes(factsText) +
        openOngoing.reduce((s, it) => s + utf8Bytes(it.text), 0) +
        activeRel.reduce((s, it) => s + utf8Bytes(it.text), 0));
    const maxBytes = (learned.budget && typeof learned.budget.max_bytes === 'number')
      ? learned.budget.max_bytes
      : (learned.max_bytes || 4000);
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
    for (const [key, label] of [['facts', '习得认知'], ['growth', '成长记录'], ['relationship', '关系底座'], ['ongoing', '进行中事项']]) {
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
    const relUpdatedAt = (learned.relationship && learned.relationship.updated_at) || '';
    const isRelInjectable = it => (
      it.status === 'confirmed'
      && !it.evidence_degraded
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

    const relErrBox = el('small', 'muted', '');
    async function saveRelationshipItems(nextItems, triggerBtn) {
      relErrBox.textContent = '';
      const res = await reqJson(req, '/api/peter-page', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
          action: 'save_relationship',
          items: nextItems,
          expected_updated_at: relUpdatedAt,
        }),
      });
      if (!res.ok) {
        if (triggerBtn) triggerBtn.disabled = false;
        relErrBox.textContent = `保存失败：${res.data?.error || res.error || '请刷新后重试'}`;
        return false;
      }
      await renderCognitionWorkspace(host, req);
      return true;
    }

    const relCard = el('article', 'veil-card');
    relCard.append(el('div', 'veil-card-head'));
    relCard.firstChild.append(
      el('h3', '', '关系底座'),
      pill(relSummaryText, confirmedInjectableRel.length ? 'good' : (activeRel.length ? 'warn' : '')),
    );
    relCard.append(relErrBox);
    if (!activeRel.length) {
      relCard.append(el('p', 'muted', '暂无有效关系底座记录。'));
    } else {
      const list = el('div', 'stack-sm');
      for (const it of activeRel) {
        const row = el('div', 'layer-item');
        row.append(el('div', 'reader-prose', it.text || ''));
        if (it.updated_at || it.source || it.locked || it.stale_ref || it.evidence_degraded || it.status) {
          const srcLabel = ({ lan: '你确认的', evidence: '有来源可查', peter: '角色自述' })[it.source] || it.source || '';
          const status = ({ confirmed: '已确认', uncertain: '未确认' })[it.status];
          const injectHint = isRelInjectable(it) ? '可注入' : '当前不注入';
          const badges = [formatTime(it.updated_at), srcLabel, status, injectHint, it.locked && '已锁定',
            it.prompt_vetoed && '已被笔记否决',
            it.evidence_state === 'rebutted' && '证据已被反驳',
            it.evidence_degraded ? '证据失效已降级' : it.stale_ref && '部分引用失效'].filter(Boolean);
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

        const actions = el('div', 'workspace-links');
        if (!isRelInjectable(it)) {
          const okBtn = btn('确认生效', 'sm primary');
          okBtn.addEventListener('click', async () => {
            okBtn.disabled = true;
            const next = relItems.map(r => (r.id === it.id
              ? { ...r, status: 'confirmed', source: 'lan', evidence_degraded: false, stale_ref: false }
              : r));
            await saveRelationshipItems(next, okBtn);
          });
          actions.append(okBtn);
        }
        const vetoBtn = btn('否决/标记过时', 'sm');
        vetoBtn.addEventListener('click', async () => {
          vetoBtn.disabled = true;
          const next = relItems.map(r => (r.id === it.id ? { ...r, status: 'outdated' } : r));
          await saveRelationshipItems(next, vetoBtn);
        });
        actions.append(vetoBtn);
        const editBtn = btn('编辑这条', 'sm');
        editBtn.addEventListener('click', () => {
          const input = el('textarea', 'peter-textarea');
          input.setAttribute('aria-label', '关系记录正文');
          input.value = it.text || '';
          const save = btn('保存修改', 'sm primary');
          const cancel = btn('取消', 'sm');
          const form = el('div', 'stack-sm');
          form.append(input, save, cancel);
          editBtn.disabled = true;
          cancel.addEventListener('click', () => { form.remove(); editBtn.disabled = false; });
          save.addEventListener('click', async () => {
            save.disabled = true;
            await saveRelationshipItems(relItems.map(r => r.id === it.id ? { ...r, text: input.value } : r), save);
          });
          row.append(form);
          input.focus();
        });
        actions.append(editBtn);
        row.append(actions);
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
        if (it.id) {
          const restoreBtn = btn('恢复为当前', 'sm');
          restoreBtn.addEventListener('click', async () => {
            restoreBtn.disabled = true;
            relErrBox.textContent = '';
            const res = await reqJson(req, '/api/peter-page', {
              method: 'POST',
              headers: { 'Content-Type': 'application/json' },
              body: JSON.stringify({
                action: 'restore_relationship',
                id: it.id,
                expected_updated_at: relUpdatedAt,
              }),
            });
            if (!res.ok) {
              restoreBtn.disabled = false;
              relErrBox.textContent = `恢复失败：${res.data?.error || res.error || '请刷新后重试'}`;
              return;
            }
            await renderCognitionWorkspace(host, req);
          });
          sRow.append(restoreBtn);
        }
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
    const factsCard = sectionCard('facts', '习得认知');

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

    // P6-S6-3: Consolidation results, evidence provenance, cognitive evolution & P7 experience candidates.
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
          `今日费用 ¥${budget.spent_cny ?? '0'} / 上限 ¥${budget.daily_cap_cny ?? '0.05'} · `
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
        consCard.append(el('p', 'muted', '暂无后台认知巩固记录。可在「记忆监控」或「预算管理」页开启灰度体验。'));
      } else {
        for (const run of runs.slice(0, 6)) {
          const box = el('div', 'veil-subpanel');
          const res = run.results || {};
          const cogList = Array.isArray(res.cognition_updates) ? res.cognition_updates : [];
          const expList = Array.isArray(res.experience_candidates) ? res.experience_candidates : [];
          box.append(
            el('strong', '', `${formatTime(run.finished_at || run.started_at)} · ${run.status || ''}${run.reason ? '（' + run.reason + '）' : ''} · ¥${run.cost_cny ?? 0}`),
            el('small', 'muted', `输入：新记忆 ${(run.inputs?.new_memory_ids || []).length} 条 / 历史锚点 ${(run.inputs?.anchor_memory_ids || []).length} 条 / 自主经历 ${(run.inputs?.autonomy_ids || []).length} 条`),
          );
          for (const u of cogList) {
            const row = el('div', 'flat-entry');
            const kindLbl = u.kind === 'revision' ? '修订认知' : '新增认知';
            row.append(
              el('strong', '', `[${kindLbl} · ${u.section}] ${effLabels[u.effective_status] || u.effective_status || ''}`),
              el('div', 'reader-prose', u.replace_old_text ? `旧：${u.replace_old_text}\n新：${u.text}` : (u.text || '')),
              el('small', 'muted', `形成原因：${u.reason || '无'} · 证据来源：${(u.evidence_refs || []).join('、') || '无'}`),
            );
            box.append(row);
          }
          if (expList.length) {
            box.append(el('small', 'muted', `提炼 P7 情境经验候选 ${expList.length} 条（不占 HEAD 前缀）`));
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
          const detailBox = el('div', 'veil-subpanel');
          detailBox.hidden = true;
          const detailBtn = btn('来源、演化与反馈', 'sm');
          detailBtn.addEventListener('click', async () => {
            detailBox.hidden = !detailBox.hidden;
            if (detailBox.dataset.loaded === '1') return;
            detailBtn.disabled = true;
            const [detailRes, feedbackRes] = await Promise.all([
              reqJson(req, `/api/brain/experience-detail?id=${encodeURIComponent(item.id)}`),
              reqJson(req, `/api/brain/experience-feedback?exp_id=${encodeURIComponent(item.id)}&limit=200`),
            ]);
            detailBtn.disabled = false;
            detailBox.replaceChildren();
            if (detailRes.ok && detailRes.data?.ok) {
              const det = detailRes.data;
              detailBox.append(el('strong', '', '来源与演化'));
              const history = Array.isArray(det.history) ? det.history : [];
              for (const verRow of history) {
                const vBox = el('div', 'flat-entry');
                vBox.append(el('strong', '', `${verRow.id} · ${verRow.status} · ${verRow.experience_type || ''}`));
                if (verRow.diff_from_previous?.length) {
                  vBox.append(el('pre', 'reader-prose', verRow.diff_from_previous.join('\n')));
                }
                if (verRow.trigger_diff_from_previous?.length) {
                  vBox.append(el('pre', 'reader-prose', verRow.trigger_diff_from_previous.join('\n')));
                }
                vBox.append(el('small', 'muted',
                  `适用条件：${verRow.trigger_condition || ''} · 例外：${(verRow.exceptions || []).join('；') || '无'}`
                  + ` · 更新：${formatTime(verRow.updated_at || verRow.created_at)}`));
                detailBox.append(vBox);
              }
            }
            if (feedbackRes.ok && feedbackRes.data?.available) {
              detailBox.append(el('strong', '', `反馈账本（${feedbackRes.data.counts?.active || 0} 条有效 / ${feedbackRes.data.counts?.removed || 0} 条已删除）`));
              for (const fb of (feedbackRes.data.items || []).slice(0, 40)) {
                const fbRow = el('div', 'flat-entry');
                fbRow.append(el('small', '',
                  `${formatTime(fb.at)} · ${fb.event_type}${fb.outcome ? ' · ' + fb.outcome : ''}${fb.stance ? ' · ' + fb.stance : ''}`
                  + `${fb.tier ? ' · ' + fb.tier : ''}${fb.tool ? ' · ' + fb.tool : ''}${fb.state ? ' · ' + fb.state : ''}`
                  + `${fb.detail ? ' · ' + fb.detail : ''}${fb.removed ? ' · 已删除' : ''}`));
                if (fb.event_type === 'feedback_purged') {
                  fbRow.append(el('small', 'muted', '已删除反馈的 ID：' + (fb.purged_event_id || '未知')
                    + '。历史备份需要单独清点和授权；本记录不证明旧副本已清除。'));
                  detailBox.append(fbRow);
                  continue;
                }
                const fbAct = el('div', 'workspace-links');
                const action = fb.removed ? 'restore' : 'remove';
                const actionBtn = btn(fb.removed ? '恢复参与统计' : '删除并停止参与统计', 'sm');
                actionBtn.addEventListener('click', async () => {
                  actionBtn.disabled = true;
                  const out = await reqJson(req, '/api/brain/experience-feedback', {
                    method: 'POST', headers: { 'Content-Type': 'application/json' },
                    body: JSON.stringify({ event_ids: [fb.event_id], action }),
                  });
                  actionBtn.disabled = false;
                  if (!out.ok || !out.data?.ok) {
                    alert(out.data?.error || '操作失败。');
                    return;
                  }
                  renderCognitionWorkspace(host, req);
                });
                const purgeBtn = btn('永久删除', 'sm');
                purgeBtn.addEventListener('click', async () => {
                  if (!window.confirm('这会永久移除本机反馈原文，不能撤销。历史备份需要单独授权。确定继续？')) return;
                  purgeBtn.disabled = true;
                  const out = await reqJson(req, '/api/brain/experience-feedback', {
                    method: 'POST', headers: { 'Content-Type': 'application/json' },
                    body: JSON.stringify({ event_ids: [fb.event_id], action: 'purge' }),
                  });
                  purgeBtn.disabled = false;
                  if (!out.ok || !out.data?.ok) {
                    alert(out.data?.error || '永久删除失败。');
                    return;
                  }
                  renderCognitionWorkspace(host, req);
                });
                fbAct.append(actionBtn, purgeBtn);
                fbRow.append(fbAct);
                detailBox.append(fbRow);
              }
            }
            detailBox.dataset.loaded = '1';
          });
          const act = el('div', 'workspace-links');
          act.append(detailBtn);
          if (item.status !== 'confirmed') {
            const okBtn = btn('标为已确认', 'sm primary');
            okBtn.addEventListener('click', async () => {
              okBtn.disabled = true;
              await reqJson(req, '/api/brain/consolidation/experience', {
                method: 'POST', headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({ id: item.id, action: 'confirm' }),
              });
              renderCognitionWorkspace(host, req);
            });
            act.append(okBtn);
          }
          const vetoBtn = btn('否决', 'sm');
          vetoBtn.addEventListener('click', async () => {
            vetoBtn.disabled = true;
            await reqJson(req, '/api/brain/consolidation/experience', {
              method: 'POST', headers: { 'Content-Type': 'application/json' },
              body: JSON.stringify({ id: item.id, action: 'veto' }),
            });
            renderCognitionWorkspace(host, req);
          });
          act.append(vetoBtn);
          if (item.status === 'confirmed' || item.status === 'uncertain') {
            const outBtn = btn('标为过时', 'sm');
            outBtn.addEventListener('click', async () => {
              outBtn.disabled = true;
              await reqJson(req, '/api/brain/consolidation/experience', {
                method: 'POST', headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({ id: item.id, action: 'outdated' }),
              });
              renderCognitionWorkspace(host, req);
            });
            act.append(outBtn);
          }
          if (item.status === 'outdated' || item.status === 'vetoed') {
            const restoreBtn = btn('恢复', 'sm');
            restoreBtn.addEventListener('click', async () => {
              restoreBtn.disabled = true;
              await reqJson(req, '/api/brain/consolidation/experience', {
                method: 'POST', headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({ id: item.id, action: 'restore' }),
              });
              renderCognitionWorkspace(host, req);
            });
            act.append(restoreBtn);
          }
          const lockBtn = btn(item.locked ? '解锁' : '锁定', 'sm');
          lockBtn.addEventListener('click', async () => {
            lockBtn.disabled = true;
            await reqJson(req, '/api/brain/consolidation/experience', {
              method: 'POST', headers: { 'Content-Type': 'application/json' },
              body: JSON.stringify({ id: item.id, action: item.locked ? 'unlock' : 'lock' }),
            });
            renderCognitionWorkspace(host, req);
          });
          act.append(lockBtn);
          row.append(act, detailBox);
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

  return {renderEventsWorkspace, renderCognitionWorkspace};
};
