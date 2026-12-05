'use strict';
// Read-only recall traces and the Brain health workspace.
window.createVeilBrainDiagnostics = function ({
  el, pill, btn, formatTime, renderEmptyState, reqJson, copyText, openBrainModal, setHealthWarning,
}) {
  let recallRenderSeq = 0;

  async function renderRecallWorkspace(host, req, focusTurnId = null) {
    const renderSeq = ++recallRenderSeq;
    host.replaceChildren(el('p', '', '正在读取记忆召回链路与开销快照…'));

    let page = 1;
    let filterDate = '';
    let filterPurpose = '';
    let filterModel = '';

    const filterBar = el('div', 'inline-controls');
    const dateInp = el('input', 'veil-input');
    dateInp.type = 'date';
    const purpSel = el('select', 'veil-input');
    for (const opt of [['', '全部用途'], ['chat', '日常对话'], ['experience', '经历整理'], ['judge', '想起判官']]) {
      const o = el('option', '', opt[1]);
      o.value = opt[0];
      purpSel.append(o);
    }
    const modelInp = el('input', 'veil-input');
    modelInp.placeholder = '筛选模型…';
    const searchBtn = btn('筛选', 'sm');
    filterBar.append(dateInp, purpSel, modelInp, searchBtn);

    const trendCard = el('article', 'veil-card');
    const p7RecallCard = el('article', 'veil-card');
    p7RecallCard.append(el('h3', '', 'P7 召回与注入诊断'), el('p', 'muted', '正在读取真实 P7 槽位…'));
    async function loadP7Recall() {
      const res = await reqJson(req, '/api/brain/p7-recall?limit=30');
      if (!res.ok || !res.data?.available) {
        p7RecallCard.replaceChildren(el('h3', '', 'P7 召回与注入诊断'),
          el('p', 'muted', '暂无 P7 运行记录（默认关闭；开启并产生一次请求后这里会显示真实诊断）。'));
        return;
      }
      const items = res.data.items || [];
      p7RecallCard.replaceChildren(el('h3', '', `P7 召回与注入诊断（最近 ${items.length} 轮）`));
      if (!items.length) {
        p7RecallCard.append(el('p', 'muted', '暂无 P7 运行记录（默认关闭；开启并产生一次请求后这里会显示真实诊断）。'));
        return;
      }
      for (const turn of items) {
        const box = el('div', 'veil-subpanel');
        box.append(
          el('strong', '', `${formatTime(turn.time)} · ${turn.status} · 注入 ${turn.selected} 条 · ${turn.used_tokens}/${turn.budget_tokens} tokens`),
          el('small', 'muted', `请求 ${turn.request_id || '—'}${turn.autonomy_run_id ? ' · 自主 ' + turn.autonomy_run_id : ''}`
            + ` · Provider 候选 ${turn.provider_selected}`
            + (turn.filter_reasons?.length ? ` · 过滤：${turn.filter_reasons.join('、')}` : '')),
        );
        for (const exp of (turn.injected_items || [])) {
          const cur = exp.current || {};
          box.append(el('div', 'reader-prose',
            `[${exp.id}] 历史注入：${exp.status || 'unknown'} · ${exp.tier || '—'} · 匹配 ${typeof exp.match_score === 'number' ? exp.match_score.toFixed(3) : '—'}`
            + (exp.content_source === 'current_fallback' ? ' · 旧记录未存正文，以下为当前回退' : '')
            + `\n历史触发：${exp.trigger_condition || ''}\n历史指导：${exp.guidance || ''}`
            + `\n当前状态：${cur.status || '—'} · ${cur.tier || '—'}`
            + (cur.guidance ? `\n当前指导：${cur.guidance}` : '')
            + (cur.superseded_by ? `\n已被 ${cur.superseded_by} 替代` : '')));
        }
        if (Array.isArray(turn.candidates) && turn.candidates.length) {
          box.append(el('small', 'muted',
            `候选召回 ${turn.candidate_pool || turn.candidates.length} 条（匹配上限 ${turn.item_limit || '—'}，列表上限 ${turn.candidates.length}${turn.candidates_truncated ? '，已截断' : ''}）`));
          for (const cand of turn.candidates) {
            const channels = cand.channels || {};
            box.append(el('small', 'muted',
              `· ${cand.id} · ${cand.decision} · 分 ${typeof cand.score === 'number' ? cand.score.toFixed(3) : '—'}`
              + ` · 语义 ${typeof channels.semantic === 'number' ? channels.semantic.toFixed(2) : '—'}`
              + ` · 情境 ${typeof channels.signal === 'number' ? channels.signal.toFixed(2) : '—'}`
              + ` · 词法 ${typeof channels.lexical === 'number' ? channels.lexical.toFixed(2) : '—'}`
              + (cand.reasons?.length ? ` · ${cand.reasons.join('、')}` : '')));
          }
        }
        for (const delivery of (turn.delivery || [])) {
          box.append(el('small', 'muted',
            `反馈链路：${delivery.event_type}${delivery.outcome ? ' · ' + delivery.outcome : ''}`
            + `${delivery.tool ? ' · ' + delivery.tool : ''}${delivery.state ? ' · ' + delivery.state : ''}`));
        }
        p7RecallCard.append(box);
      }
    }
    loadP7Recall();
    const split = el('div', 'split-reader');
    const listPane = el('div', 'index-pane');
    const detailPane = el('article', 'veil-card reader-pane');
    const pager = el('div', 'inline-controls');
    let selectedId = focusTurnId || '';
    let detailSeq = 0;
    let turnsSeq = 0;

    async function loadTurns() {
      const seq = ++turnsSeq;
      const qs = new URLSearchParams({ page: String(page), limit: '20' });
      if (filterDate) qs.set('date', filterDate);
      if (filterPurpose) qs.set('purpose', filterPurpose);
      if (filterModel) qs.set('model', filterModel);
      const res = await reqJson(req, `/api/brain/recall-turns?${qs.toString()}`);
      if (seq !== turnsSeq || renderSeq !== recallRenderSeq) return;
      const items = res.data?.items || [];
      const total = res.data?.total || 0;
      const trends = res.data?.trends || [];

      if (trends.length) {
        const lastT = trends[trends.length - 1];
        const totalTurns = trends.reduce((s, t) => s + t.turns, 0);
        const totalMemTok = trends.reduce((s, t) => s + (t.mem_tokens_sum || 0), 0);
        const head = el('div', 'veil-card-head');
        head.append(
          el('h3', '', '历史召回与注入趋势'),
          el('small', '', `近 ${trends.length} 天累计 ${totalTurns} 轮 · 记忆注入 ${totalMemTok} tokens · 最近一日关系底座命中 ${lastT.base_hits} 次`),
        );
        const maxTurns = Math.max(1, ...trends.map(t => t.turns || 0));
        const bars = el('div', 'recall-trend-bars');
        const lbls = el('div', 'recall-trend-labels');
        for (const t of trends) {
          const col = el('div', 'recall-trend-col');
          col.title = `${t.date}：${t.turns} 轮，关系底座 ${t.base_hits}，记忆注入 ${t.mem_tokens_sum || 0} tokens`;
          col.append(el('span', 'bar-val-label', `${t.turns}`));
          const bar = el('div', 'recall-trend-bar');
          bar.style.height = `${Math.max(8, Math.round(((t.turns || 0) / maxTurns) * 64))}px`;
          col.append(bar);
          bars.append(col);
          lbls.append(el('span', '', (t.date || '').slice(5).replace('-', '/')));
        }
        trendCard.replaceChildren(head, bars, lbls);
      } else {
        trendCard.replaceChildren(el('h3', '', '历史召回与注入趋势'), el('p', 'muted', '暂无足够历史轮次数据'));
      }

      listPane.replaceChildren();
      if (!items.length) {
        listPane.append(renderEmptyState('暂无匹配的召回轮次', '调整筛选条件或完成一轮对话后查看。'));
        detailPane.replaceChildren();
        return;
      }

      if (!selectedId || !items.some(it => it.request_id === selectedId)) {
        selectedId = items[0].request_id;
      }
      for (const it of items) {
        const row = el('button', 'index-item');
        row.type = 'button';
        row.dataset.turnId = it.request_id;
        row.setAttribute('aria-current', String(it.request_id === selectedId));
        row.append(
          el('div', 'index-title', it.summary || '对话轮次'),
          el('div', 'index-meta', `${formatTime(it.time)} · ${it.model} · ${it.purpose_label || it.purpose}`),
        );
        row.addEventListener('click', () => showTurn(it));
        listPane.append(row);
      }

      pager.replaceChildren();
      const prevBtn = btn('上一页', 'sm');
      prevBtn.disabled = page <= 1;
      prevBtn.addEventListener('click', () => { page = Math.max(1, page - 1); loadTurns(); });
      const nextBtn = btn('下一页', 'sm');
      nextBtn.disabled = page * 20 >= total;
      nextBtn.addEventListener('click', () => { page += 1; loadTurns(); });
      const covNote = res.data?.coverage_note ? ` · ${res.data.coverage_note}` : '';
      pager.append(prevBtn, el('span', 'muted', `第 ${page} 页 / 共 ${total} 轮${covNote}`), nextBtn);

      const activeItem = items.find(it => it.request_id === selectedId) || items[0];
      if (activeItem) await showTurn(activeItem);
    }

    searchBtn.addEventListener('click', () => {
      page = 1;
      filterDate = dateInp.value;
      filterPurpose = purpSel.value;
      filterModel = modelInp.value.trim();
      loadTurns();
    });

    async function showTurn(item) {
      const tid = String(item.request_id || item.id || '');
      selectedId = tid;
      const seq = ++detailSeq;
      for (const n of listPane.querySelectorAll('.index-item')) {
        n.setAttribute('aria-current', String(n.dataset.turnId === tid));
      }
      detailPane.replaceChildren(el('p', '', '正在加载该轮召回层级详情…'));

      const tk = item.tokens || {};
      const head = el('div', 'veil-card-head');
      head.append(el('h3', '', item.summary || '单轮召回与注入分析'));
      const headActions = el('div', 'inline-controls');
      const copyBtn = btn('复制单轮诊断报告', 'sm primary');
      const previewBtn = btn('预览报告', 'sm');
      previewBtn.hidden = true;
      let lastTurnReport = '';
      copyBtn.addEventListener('click', async () => {
        const rep = await reqJson(req, `/api/brain/recall-report?request_id=${encodeURIComponent(tid)}`);
        if (rep.ok && rep.data?.markdown) {
          lastTurnReport = rep.data.markdown;
          previewBtn.hidden = false;
          const ok = await copyText(rep.data.markdown);
          copyBtn.textContent = ok ? '已复制诊断报告 ✓' : '已生成（点击预览）';
          setTimeout(() => { copyBtn.textContent = '复制单轮诊断报告'; }, 2000);
        }
      });
      previewBtn.addEventListener('click', () => {
        if (!lastTurnReport) return;
        openBrainModal('单轮召回与注入诊断报告', `${formatTime(item.time)} · ${item.model}`, body => {
          body.append(el('pre', 'report-preview-box', lastTurnReport));
        });
      });
      headActions.append(copyBtn, previewBtn);
      head.append(headActions);

      const meta = el('p', 'muted', `${formatTime(item.time)} · ${item.model} · ${item.purpose_label || item.purpose}`);

      // Flat metric strip (Token, Cache, Cost) — never coerce missing cache to 0
      const metricStrip = el('div', 'flat-metric-strip');
      const cacheText = tk.cache_hit != null
        ? `${tk.cache_hit}${tk.cache_hit_rate != null ? ` (${tk.cache_hit_rate}%)` : ''}`
        : '未记录';
      const tCards = [
        ['快照预估 Token', tk.estimated != null ? String(tk.estimated) : '未记录'],
        ['实际输入 / 输出', tk.actual_input != null ? `${tk.actual_input} / ${tk.actual_output ?? '-'}` : '未计量（上游未返回）'],
        ['缓存命中', cacheText],
        ['记忆注入 Token', tk.memory_tokens != null ? String(tk.memory_tokens) : '未记录'],
        ['结算费用', item.cost_cny != null ? `¥${item.cost_cny}` : '暂无结算'],
      ];
      for (const [lbl, val] of tCards) {
        const c = el('div', 'flat-metric-cell');
        c.append(el('small', '', lbl), el('strong', '', val));
        metricStrip.append(c);
      }

      // 1. Six-layer Recall Chain (distinguish hit / not_hit / not_run / missing)
      const chainBlock = el('div', 'recall-section-block');
      chainBlock.append(el('h4', '', '实际召回链路'));
      const chainGrid = el('div', 'recall-chain-grid');
      const chainSteps = item.recall_chain || [];
      if (item.recall_evidence_state === 'missing') {
        chainGrid.append(el('p', 'muted', '该轮未记录召回追踪证据（证据缺失，不等同于未命中）。'));
      } else if (chainSteps.length) {
        for (const st of chainSteps) {
          const cell = el('div', 'recall-chain-step');
          let badgeText = '未命中';
          let badgeTone = '';
          if (st.state === 'missing') { badgeText = '证据缺失'; badgeTone = 'warn'; }
          else if (st.state === 'not_run') { badgeText = '未执行'; }
          else if (st.state === 'hit' || (st.count != null && st.count > 0)) { badgeText = `命中 ${st.count}`; badgeTone = 'good'; }
          cell.append(el('span', '', st.label), pill(badgeText, badgeTone));
          const base = st.key === 'relationship_base' ? st.detail : null;
          if (base && typeof base === 'object') {
            const size = value => Array.isArray(value) ? value.length : '?';
            cell.append(el('small', 'muted',
              `存储 ${base.stored_count ?? '?'} / 有效 ${base.active_count ?? '?'} / 初选 ${size(base.preselected_items)} / 选中 ${size(base.selected_items)} / 注入 ${st.count ?? '?'}`));
            if (base.reason) cell.append(el('small', 'muted', base.reason));
            if (base.dropped?.length) cell.append(el('small', 'muted',
              base.dropped.map(row => `${row.id}（${row.reason}）`).join('；')));
          }
          chainGrid.append(cell);
        }
      } else {
        chainGrid.append(el('p', 'muted', '暂无召回链路分层数据'));
      }
      chainBlock.append(chainGrid);

      // 2. Candidate vs Final Injected Comparison
      const diffBlock = el('div', 'recall-section-block');
      const cands = item.candidates || [];
      const injected = item.injected || [];
      const dropped = item.dropped_candidates || [];
      diffBlock.append(el('h4', '', `候选检索 (${cands.length}) 与最终注入 (${injected.length}) 对比`));
      const diffGrid = el('div', 'candidate-diff-grid');

      const injCol = el('div', 'candidate-col');
      injCol.append(el('small', 'muted', `最终注入记忆（${injected.length} 条）`));
      if (injected.length) {
        for (const m of injected) {
          const row = el('div', 'candidate-row');
          const mid = m.memory_id || m.id || '';
          const scoreStr = m.score != null ? ` · 相关度 ${Number(m.score).toFixed(2)}` : '';
          const layerStr = m.layer ? ` · ${m.layer}` : '';
          row.append(
            el('strong', '', m.title || mid || '记忆'),
            el('small', 'muted', `已注入${layerStr}${scoreStr}`),
          );
          injCol.append(row);
        }
      } else {
        injCol.append(el('p', 'muted', item.recall_evidence_state === 'missing' ? '召回证据缺失' : '本轮无注入记忆'));
      }

      const dropCol = el('div', 'candidate-col');
      dropCol.append(el('small', 'muted', `未入选候选（${dropped.length} 条）`));
      if (dropped.length) {
        for (const m of dropped) {
          const row = el('div', 'candidate-row');
          const mid = m.memory_id || m.id || '';
          const scoreStr = m.score != null ? ` · 相关度 ${Number(m.score).toFixed(2)}` : '';
          row.append(
            el('strong', '', m.title || mid || '候选记忆'),
            el('small', 'muted', `${m.drop_reason || '未记录未入选原因（证据缺失）'}${scoreStr}`),
          );
          dropCol.append(row);
        }
      } else {
        dropCol.append(el('p', 'muted', item.recall_evidence_state === 'missing' ? '召回证据缺失' : '无未入选候选'));
      }
      diffGrid.append(injCol, dropCol);
      diffBlock.append(diffGrid);

      // 3. Prompt Section Token Breakdown (explicitly labeled as pre-send snapshot estimate)
      const secBlock = el('div', 'recall-section-block');
      const sections = item.prompt_sections || [];
      const estSum = sections.reduce((acc, s) => acc + Number(s.tokens || 0), 0);
      const secHead = el('div', 'veil-card-head');
      secHead.append(
        el('h4', '', 'Prompt 分区 Token 分布（发送前快照估算）'),
        el('small', 'muted', tk.actual_input != null ? `分区估算合计 ${estSum} tok · 上游实测输入 ${tk.actual_input} tok` : `分区估算合计 ${estSum} tok`),
      );
      secBlock.append(secHead, el('small', 'muted', '各分区为发送前按规则估算，实际计费输入以上游模型返回的「实际输入 Token」为准。'));
      if (sections.length) {
        const maxSec = Math.max(1, ...sections.map(s => Number(s.tokens || 0)));
        const secList = el('div', 'prompt-sec-list');
        for (const sec of sections) {
          const tok = Number(sec.tokens || 0);
          const row = el('div', 'prompt-sec-row');
          const track = el('div', 'prompt-sec-track');
          const fill = el('div', 'prompt-sec-fill');
          fill.style.width = `${Math.max(3, Math.round((tok / maxSec) * 100))}%`;
          track.append(fill);
          row.append(
            el('span', '', sec.label || sec.name || '分区'),
            track,
            el('span', 'prompt-sec-val', `${tok} tok`),
          );
          secList.append(row);
        }
        secBlock.append(secList);
      } else {
        secBlock.append(el('p', 'muted', '该轮未记录 Prompt 分区明细'));
      }

      const det = el('details', 'tech-evidence');
      det.append(el('summary', '', '查看原始请求快照与追踪数据'));
      det.append(el('pre', 'diff-box', JSON.stringify(item, null, 2)));

      if (seq !== detailSeq) return;
      detailPane.replaceChildren(head, meta, metricStrip, chainBlock, diffBlock, secBlock, det);
    }

    split.append(listPane, detailPane);
    host.replaceChildren(filterBar, p7RecallCard, trendCard, split, pager);
    await loadTurns();
    return;
  }

  function describeHealthPeriod(period) {
    // An unfinished period has no counts. Zeros and "no snapshots" would look like a checked empty range.
    const lines = [];
    const samples = [];
    if (!period || !period.requested) return { lines, samples };
    if (period.status === 'incomplete' || period.status === 'unavailable') {
      lines.push({ text: '指定期间检查未完成，计数未统计。' });
      lines.push({ muted: true, text: '历史快照：本轮未完成，不判断有没有快照。' });
      return { lines, samples };
    }
    const growth = period.growth || {};
    lines.push({
      text: `期间新增：记忆 ${growth.memories_created ?? 0} 条 · 事件 ${growth.events_created ?? 0} 个 · 阶段 ${growth.event_stages ?? 0} 个 · 版本 ${growth.versions ?? 0} 条 · 认知版本变更 ${growth.learned_context_changes ?? 0} 条`,
    });
    lines.push({
      text: `期间重复：${period.duplicates?.count ?? 0} 组 · 碎片：${period.fragments?.count ?? 0} 条 · 悬空引用：${period.dangling?.count ?? 0} 处 · 索引异常：${period.index_anomalies?.count ?? 0} 条`,
    });
    const coverage = period.coverage || {};
    if (coverage.note) lines.push({ muted: true, text: `证据边界：${coverage.note}` });
    const hist = period.historical_state || {};
    if (hist.available && hist.delta_known === false) {
      lines.push({ text: `历史快照：${hist.observations || 0} 次完整记录，变化未知。` });
      if (hist.limit) lines.push({ muted: true, text: hist.limit });
    } else if (hist.available) {
      const delta = hist.delta || {};
      lines.push({
        text: `历史快照：${hist.observations || 0} 次 · 活跃记忆变化 ${delta.active_memories ?? '—'} · 事件变化 ${delta.events_total ?? '—'}`,
      });
      lines.push({ muted: true, text: hist.limit || '快照只记录每日总量。' });
      if (hist.coverage === 'partial') lines.push({ muted: true, text: `快照覆盖不完整：${hist.reason || ''}` });
    } else {
      lines.push({ muted: true, text: '该时间段没有巡检历史快照；只报告有库内时间字段支持的期间变化，不推断当时整体健康状态。' });
    }
    for (const [key, label] of [['duplicates', '重复'], ['fragments', '碎片'], ['dangling', '悬空引用'], ['index_anomalies', '索引异常']]) {
      for (const ev of (period[key]?.evidences || []).slice(0, 4)) samples.push(`${label}｜${ev.label || ''}：${ev.note || ''}`);
    }
    return { lines, samples };
  }

  // =========================================================================
  // 6. Strictly Read-Only P5 Health Center (brain-health)
  // =========================================================================
  function validHealthSettings(settings) {
    return Boolean(settings && typeof settings === 'object'
      && typeof settings.enabled === 'boolean'
      && ['daily_night', 'every_6h', 'manual_only'].includes(settings.schedule));
  }

  async function renderHealthWorkspace(host, req) {
    host.replaceChildren(el('p', '', '正在加载只读健康报告与巡检设置…'));
    let healthSettings = null;
    let healthControls = null;
    let healthSaveSeq = 0;
    let filterFrom = '';
    let filterTo = '';

    async function drawHealth(payload) {
      const report = payload?.report || payload || {};
      // A scan response carries only the report; keep the saved settings instead of redrawing
      // the form with defaults that a later save would write back to disk. A malformed/missing
      // settings payload must not produce a saveable form: that form's defaults would overwrite
      // the real schedule on the next save.
      const candidate = payload && Object.prototype.hasOwnProperty.call(payload, 'settings')
        ? payload.settings : healthSettings;
      if (!validHealthSettings(candidate)) {
        host.replaceChildren(renderEmptyState(
          '巡检设置未能加载，已停止显示保存表单',
          '为避免用默认值覆盖你的原配置，请检查后端服务后重新打开本页。'));
        return;
      }
      const settings = candidate;
      healthSettings = settings;
      const sum = report.summary || { status: 'good', status_label: '尚未运行检查', total_checks: 0, good_count: 0, warn_count: 0, error_count: 0 };
      const checks = report.checks || [];
      const healthWarnFlag = Boolean(sum.warn_count || sum.error_count);
      setHealthWarning(healthWarnFlag);
      const dot = document.getElementById('subnav-health-dot');
      if (dot) dot.hidden = !healthWarnFlag;

      const wrap = el('div', 'workspace-content');

      // Summary banner
      const banner = el('div', 'health-summary-banner');
      const lead = el('div', 'health-status-lead');
      const iconCls = sum.warn_count || sum.error_count ? 'warn' : 'good';
      const statusBadge = el('div', `health-status-icon ${iconCls}`);
      statusBadge.append(el('span', `health-badge-dot ${iconCls}`));
      lead.append(statusBadge);
      const leadText = el('div');
      const scopeLabel = report.scope?.label || (report.from_date || report.to_date ? '全库当前 + 指定期间' : '全库当前');
      leadText.append(
        el('h3', '', sum.status_label || '状态正常'),
        el('small', '', `检查时间: ${formatTime(report.scanned_at)} · 耗时 ${report.duration_ms ?? 0}ms · 数据范围: ${scopeLabel} · 只读核验 · 零模型消耗`),
      );
      lead.append(leadText);

      const scanBtn = btn('立即全面检查', 'primary sm');
      const copyReportBtn = btn('复制巡检报告', 'sm');
      const previewHealthBtn = btn('预览报告', 'sm');
      previewHealthBtn.hidden = true;
      const exportBtn = btn('导出脱敏报告', 'sm');
      const bannerMsg = el('small', '', '');
      const btnGroup = el('div', 'workspace-links');
      btnGroup.append(scanBtn, copyReportBtn, previewHealthBtn, exportBtn, bannerMsg);
      banner.append(lead, btnGroup);

      // Date range filter bar for Health Scan
      const rangeBar = el('div', 'inline-controls');
      const fromInp = el('input', 'veil-input');
      fromInp.type = 'date';
      fromInp.value = filterFrom;
      fromInp.ariaLabel = '巡检开始日期';
      const toInp = el('input', 'veil-input');
      toInp.type = 'date';
      toInp.value = filterTo;
      toInp.ariaLabel = '巡检结束日期';
      const rangeScanBtn = btn('按日期范围巡检', 'sm');
      rangeBar.append(el('small', 'muted', '指定日期范围：'), fromInp, el('span', '', '至'), toInp, rangeScanBtn);

      // Period slice: shown separately from whole-database health so a filtered run is never
      // mistaken for "this was the database's state back then". Missing history is stated, not guessed.
      const period = report.period || {};
      let periodCard = null;
      if (period.requested) {
        periodCard = el('article', 'veil-card');
        const pHead = el('div', 'veil-card-head');
        pHead.append(el('h3', '', '指定期间变化与异常（与全库当前分开）'),
          pill(`${report.from_date || '最早'} 至 ${report.to_date || '最新'}`, 'warn'));
        const described = describeHealthPeriod(period);
        const pBody = el('div', 'stack-sm');
        for (const line of described.lines) pBody.append(el('div', line.muted ? 'muted' : '', line.text));
        if (described.samples.length) {
          const ul = el('ul', 'model-list');
          for (const line of described.samples) ul.append(el('li', '', line));
          pBody.append(ul);
        }
        periodCard.append(pHead, pBody);
      }

      let lastHealthReportText = '';

      // KPI stats row inside banner
      const stats = report.stats || {};
      const kpis = el('div', 'health-kpis');
      for (const [lbl, val] of [
        ['活跃记忆', stats.active_memories ?? '—'],
        ['事件故事', stats.events_total ?? '—'],
        ['向量索引', stats.vectors_total ?? '—'],
        ['通过项', sum.good_count ?? 0],
        ['需关注', (sum.warn_count ?? 0) + (sum.error_count ?? 0)],
      ]) {
        const box = el('div', 'health-kpi-item');
        box.append(el('small', '', lbl), el('strong', '', val));
        kpis.append(box);
      }

      // Auto-schedule setting bar
      const schedBar = el('div', 'veil-card');
      const schedHead = el('div', 'veil-card-head');
      schedHead.append(el('h3', '', '定期只读巡检设置'), pill('不修改任何记忆'));
      const controls = el('div', 'filter-bar');
      const enabledChk = document.createElement('input');
      enabledChk.type = 'checkbox';
      enabledChk.checked = Boolean(settings.enabled);
      const chkLabel = el('label', '', '启用定期巡检 ');
      chkLabel.prepend(enabledChk);
      const schedSel = document.createElement('select');
      for (const [val, txt] of [['daily_night', '每日夜间自动检查'], ['every_6h', '每 6 小时检查'], ['manual_only', '仅手动检查']]) {
        const o = el('option', '', txt);
        o.value = val;
        schedSel.append(o);
      }
      schedSel.value = settings.schedule || 'daily_night';
      healthControls = { enabledChk, schedSel };
      const saveSchedBtn = btn('保存巡检设置', 'sm');
      const schedMsg = el('small', '', '');
      saveSchedBtn.addEventListener('click', async () => {
        const saveSeq = ++healthSaveSeq;
        saveSchedBtn.disabled = true;
        try {
          const res = await reqJson(req, '/api/brain/health/settings', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            // idle_only is not editable here; omitting it keeps whatever the backend has saved.
            body: JSON.stringify({ enabled: enabledChk.checked, schedule: schedSel.value }),
          });
          if (saveSeq !== healthSaveSeq) return;  // a newer save owns the form
          if (res.ok && res.data?.settings) {
            healthSettings = res.data.settings;
            // A concurrent manual scan may have rebuilt the form from the old cache; update the
            // live controls too, otherwise the next save would write the old cycle back.
            if (healthControls) {
              healthControls.enabledChk.checked = Boolean(healthSettings.enabled);
              healthControls.schedSel.value = healthSettings.schedule || 'daily_night';
            }
            schedMsg.textContent = '已保存设置';
          } else {
            schedMsg.textContent = res.data?.error || '保存失败';
          }
        } catch (err) {
          schedMsg.textContent = err?.message || '保存失败';
        } finally {
          if (saveSeq === healthSaveSeq) saveSchedBtn.disabled = false;
        }
      });
      controls.append(chkLabel, schedSel, saveSchedBtn, schedMsg);
      schedBar.append(schedHead, controls);

      // Checks list (human summary upfront, technical evidence collapsed)
      const sorted = [...checks].sort((a, b) => {
        const score = c => (c.severity === 'error' ? 0 : c.severity === 'warn' ? 1 : 2);
        return score(a) - score(b);
      });
      const checksWrap = el('div', '');
      for (const chk of sorted) {
        const item = el('article', 'health-item');
        const cHead = el('div', 'veil-card-head');
        cHead.append(
          el('h3', '', chk.title || ''),
          pill(chk.status_label || (chk.severity === 'good' ? '正常' : '需关注'), chk.severity === 'good' ? 'good' : (chk.severity === 'error' ? 'danger' : 'warn')),
        );
        item.append(cHead, el('p', '', chk.impact || ''));
        if (chk.p7_checks && Array.isArray(chk.p7_checks.items) && chk.p7_checks.items.length) {
          const p7Box = el('div', 'veil-subpanel');
          p7Box.append(el('strong', '',
            `P7 自动体检：${chk.p7_checks.checked || chk.p7_checks.items.length} 项，`
            + `${chk.p7_checks.warnings || 0} 项需关注`));
          for (const probe of chk.p7_checks.items) {
            const line = el('div', 'flat-entry');
            line.append(
              el('strong', '', `${probe.id || ''} ${probe.title || ''} · ${probe.status_label || ''}`),
              el('small', 'muted', probe.reason || ''),
            );
            if (Array.isArray(probe.evidences) && probe.evidences.length) {
              line.append(el('small', 'muted', `证据：${probe.evidences.join('；')}`));
            }
            if (probe.action) line.append(el('small', '', `处理入口：${probe.action}`));
            p7Box.append(line);
          }
          item.append(p7Box);
        }

        const tech = el('details', 'tech-evidence');
        if (chk.severity === 'warn' || chk.severity === 'error') tech.open = true;
        tech.append(el('summary', '', '查看检查依据与样本证据'));
        const kv = el('div', 'health-kv');
        kv.append(
          el('div', '', `检查对象：${chk.object || '记忆数据库'}`),
          el('div', '', `判断依据：${chk.basis || '—'}`),
          el('div', '', `数据来源：${chk.source || '主记忆库'}`),
          el('div', '', `可信度：${chk.confidence || '高可信'}`),
        );
        const scopeNames = { current: '全库当前', 'current+range': '全库当前 + 指定期间', range: '指定期间', 'range (all logs)': '日志当前窗口' };
        kv.append(el('div', '', '数据范围：' + (scopeNames[chk.scope] || '全库当前')));
        tech.append(kv);
        if (Array.isArray(chk.evidences) && chk.evidences.length) {
          const evList = el('ul', 'model-list');
          for (const ev of chk.evidences) {
            const li = el('li', '', `${ev.label || ''}: ${ev.note || ''}${ev.basis ? `（依据：${ev.basis}）` : ''}`);
            if (ev.memId) {
              const jump = btn('查看记忆', 'sm ghost');
              jump.addEventListener('click', () => window.veilWorkspace?.openMemory(ev.memId));
              li.append(' ', jump);
            } else if (ev.eventId) {
              const jump = btn('查看事件', 'sm ghost');
              jump.addEventListener('click', () => window.veilWorkspace?.openEvent(ev.eventId));
              li.append(' ', jump);
            }
            evList.append(li);
          }
          tech.append(evList);
        }
        item.append(tech);
        checksWrap.append(item);
      }

      const runScanWithRange = async (btnEl, defaultText) => {
        filterFrom = fromInp.value;
        filterTo = toInp.value;
        btnEl.disabled = true;
        btnEl.textContent = '巡检中…';
        try {
          const res = await reqJson(req, '/api/brain/health/scan', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ from: filterFrom, to: filterTo }),
          });
          if (!res.ok || !res.data?.report) {
            bannerMsg.textContent = res.data?.error || '巡检失败，请稍后重试。';
            return;
          }
          await drawHealth({ report: res.data.report, settings: healthSettings });
        } catch (err) {
          bannerMsg.textContent = err?.message || '巡检失败，请稍后重试。';
        } finally {
          btnEl.disabled = false;
          btnEl.textContent = defaultText;
        }
      };

      scanBtn.addEventListener('click', () => runScanWithRange(scanBtn, '立即全面检查'));
      rangeScanBtn.addEventListener('click', () => runScanWithRange(rangeScanBtn, '按日期范围巡检'));

      copyReportBtn.addEventListener('click', async () => {
        copyReportBtn.disabled = true;
        try {
          const res = await req('/api/brain/health/export?format=markdown');
          const payload = await res.json().catch(() => null);
          if (!res.ok || !payload || typeof payload.text !== 'string') {
            bannerMsg.textContent = '复制失败：后端没有返回报告正文。';
            return;
          }
          lastHealthReportText = payload.text;
          previewHealthBtn.hidden = false;
          const ok = await copyText(payload.text);
          bannerMsg.textContent = ok ? '已复制脱敏巡检报告 ✓' : '已生成报告（点击预览报告查看）';
        } catch (err) {
          bannerMsg.textContent = err?.message || '复制失败。';
        } finally {
          copyReportBtn.disabled = false;
        }
      });

      exportBtn.addEventListener('click', async () => {
        exportBtn.disabled = true;
        try {
          const res = await req('/api/brain/health/export?format=markdown');
          // The endpoint replies with {format, text}; res.text() would save the JSON wrapper.
          const payload = await res.json().catch(() => null);
          if (!res.ok || !payload || typeof payload.text !== 'string') {
            bannerMsg.textContent = '导出失败：后端没有返回报告正文。';
            return;
          }
          const blob = new Blob([payload.text], { type: 'text/markdown;charset=utf-8' });
          const url = URL.createObjectURL(blob);
          const a = document.createElement('a');
          a.href = url;
          a.download = `veil-brain-health-${new Date().toISOString().slice(0, 10)}.md`;
          a.click();
          setTimeout(() => URL.revokeObjectURL(url), 1000);
          bannerMsg.textContent = '已导出脱敏报告。';
        } catch (err) {
          bannerMsg.textContent = err?.message || '导出失败。';
        } finally {
          exportBtn.disabled = false;
        }
      });

      previewHealthBtn.addEventListener('click', () => {
        if (!lastHealthReportText) return;
        openBrainModal('健康巡检脱敏报告', '严格只读检查摘要', body => {
          body.append(el('pre', 'report-preview-box', lastHealthReportText));
        });
      });

      wrap.append(banner, rangeBar, ...(periodCard ? [periodCard] : []), kpis, schedBar, checksWrap);
      host.replaceChildren(wrap);
    }

    const healthRes = await reqJson(req, '/api/brain/health');
    if (!healthRes.ok || !healthRes.data || !validHealthSettings(healthRes.data.settings)) {
      // Do not render a writable settings form from defaults after a failed/partial read: a later
      // save would silently overwrite the real schedule. Show the failure and let the user retry.
      host.replaceChildren(renderEmptyState('暂时无法读取健康巡检数据', '请检查后端服务后重新打开本页。'));
      return;
    }
    await drawHealth(healthRes.data);
  }

  return {renderRecallWorkspace, renderHealthWorkspace};
};
