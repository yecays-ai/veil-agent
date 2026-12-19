'use strict';
// Read-only recall traces and the Brain health workspace.
window.createVeilBrainDiagnostics = function ({
  el, pill, btn, formatTime, renderEmptyState, reqJson, copyText, downloadMarkdown, setHealthWarning,
}) {
  let recallRenderSeq = 0;
  const SCHEDULE_OPTIONS = [
    ['daily_night', '每日夜间自动检查'],
    ['every_6h', '每 6 小时检查'],
    ['manual_only', '仅手动检查'],
  ];

  async function renderRecallWorkspace(host, req, focusTurnId = null) {
    const renderSeq = ++recallRenderSeq;
    host.replaceChildren(el('p', '', '正在读取记忆召回链路与开销快照…'));
    let page = 1, filterDate = '', filterPurpose = '', filterModel = '';
    const filterBar = el('div', 'inline-controls');
    const dateInp = el('input', 'veil-input');
    dateInp.type = 'date';
    const purpSel = el('select', 'veil-input');
    for (const [value, text] of [['', '全部用途'], ['chat', '日常对话'], ['experience', '经历整理'], ['judge', '想起判官']]) {
      const option = el('option', '', text);
      option.value = value;
      purpSel.append(option);
    }
    const modelInp = el('input', 'veil-input');
    modelInp.placeholder = '筛选模型…';
    const searchBtn = btn('筛选', 'sm');
    filterBar.append(dateInp, purpSel, modelInp, searchBtn);
    const trendCard = el('article', 'veil-card');
    const split = el('div', 'split-reader');
    const listPane = el('div', 'index-pane');
    const detailPane = el('article', 'veil-card reader-pane');
    const pager = el('div', 'inline-controls');
    const turnsError = el('div', 'inline-controls');
    let selectedId = focusTurnId || '';
    let detailSeq = 0, turnsSeq = 0;

    async function loadTurns() {
      const seq = ++turnsSeq;
      const qs = new URLSearchParams({ page: String(page), limit: '20' });
      if (filterDate) qs.set('date', filterDate);
      if (filterPurpose) qs.set('purpose', filterPurpose);
      if (filterModel) qs.set('model', filterModel);
      const res = await reqJson(req, `/api/brain/recall-turns?${qs.toString()}`);
      if (seq !== turnsSeq || renderSeq !== recallRenderSeq) return;
      if (!res.ok || !res.data) {
        const retry = btn('重试', 'sm');
        retry.addEventListener('click', () => loadTurns());
        turnsError.replaceChildren(el('p', 'muted', '暂时无法读取召回轮次，已加载的内容保留。'), retry);
        return;
      }
      turnsError.replaceChildren();
      const items = res.data?.items || [];
      const total = res.data?.total || 0;
      const trends = res.data?.trends || [];
      if (trends.length) {
        const lastT = trends[trends.length - 1];
        const totalTurns = trends.reduce((s, t) => s + t.turns, 0);
        const totalMemTok = trends.reduce((s, t) => s + (t.mem_tokens_sum || 0), 0);
        const head = el('div', 'veil-card-head');
        head.append(el('h3', '', '历史召回与注入趋势'),
          el('small', '', `近 ${trends.length} 天累计 ${totalTurns} 轮 · 记忆注入 ${totalMemTok} tokens · 最近一日关系底座命中 ${lastT.base_hits} 次`));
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
      if (!selectedId || !items.some(it => it.request_id === selectedId)) selectedId = items[0].request_id;
      for (const it of items) {
        const row = el('button', 'index-item');
        row.type = 'button';
        row.dataset.turnId = it.request_id;
        row.setAttribute('aria-current', String(it.request_id === selectedId));
        row.append(el('div', 'index-title', it.summary || '对话轮次'),
          el('div', 'index-meta', `${formatTime(it.time)} · ${it.model} · ${it.purpose_label || it.purpose}`));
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
        openWorkspaceModal('单轮召回与注入诊断报告', `${formatTime(item.time)} · ${item.model}`, body => {
          body.append(el('pre', 'report-preview-box', lastTurnReport));
        });
      });
      headActions.append(copyBtn, previewBtn);
      head.append(headActions);
      const meta = el('p', 'muted', `${formatTime(item.time)} · ${item.model} · ${item.purpose_label || item.purpose}`);
      const metricStrip = el('div', 'flat-metric-strip');
      const cacheText = tk.cache_hit != null
        ? `${tk.cache_hit}${tk.cache_hit_rate != null ? ` (${tk.cache_hit_rate}%)` : ''}` : '未记录';
      for (const [label, value] of [
        ['快照预估 Token', tk.estimated != null ? String(tk.estimated) : '未记录'],
        ['实际输入 / 输出', tk.actual_input != null ? `${tk.actual_input} / ${tk.actual_output ?? '-'}` : '未计量（上游未返回）'],
        ['缓存命中', cacheText],
        ['记忆注入 Token', tk.memory_tokens != null ? String(tk.memory_tokens) : '未记录'],
        ['结算费用', item.cost_cny != null ? `¥${item.cost_cny}` : '暂无结算'],
      ]) {
        const cell = el('div', 'flat-metric-cell');
        cell.append(el('small', '', label), el('strong', '', value));
        metricStrip.append(cell);
      }
      const section = title => {
        const block = el('div', 'recall-section-block');
        block.append(el('h4', '', title));
        return block;
      };
      const chainBlock = section('实际召回链路');
      const chainGrid = el('div', 'recall-chain-grid');
      const chainSteps = item.recall_chain || [];
      if (item.recall_evidence_state === 'missing') {
        chainGrid.append(el('p', 'muted', '该轮未记录召回追踪证据（证据缺失，不等同于未命中）。'));
      } else if (chainSteps.length) {
        for (const st of chainSteps) {
          const cell = el('div', 'recall-chain-step');
          let badgeText = '未命中', badgeTone = '';
          if (st.state === 'missing') { badgeText = '证据缺失'; badgeTone = 'warn'; }
          else if (st.state === 'not_run') badgeText = '未执行';
          else if (st.state === 'hit' || (st.count != null && st.count > 0)) { badgeText = `命中 ${st.count}`; badgeTone = 'good'; }
          cell.append(el('span', '', st.label), pill(badgeText, badgeTone));
          const base = st.key === 'relationship_base' ? st.detail : null;
          if (base && typeof base === 'object') {
            const size = value => Array.isArray(value) ? value.length : '?';
            cell.append(el('small', 'muted',
              `存储 ${base.stored_count ?? '?'} / 有效 ${base.active_count ?? '?'} / 初选 ${size(base.preselected_items)} / 选中 ${size(base.selected_items)} / 注入 ${st.count ?? '?'}`));
            if (base.reason) cell.append(el('small', 'muted', base.reason));
            if (base.dropped?.length) cell.append(el('small', 'muted', base.dropped.map(row => `${row.id}（${row.reason}）`).join('；')));
          }
          chainGrid.append(cell);
        }
      } else {
        chainGrid.append(el('p', 'muted', '暂无召回链路分层数据'));
      }
      chainBlock.append(chainGrid);
      const injected = item.injected || [], dropped = item.dropped_candidates || [];
      const diffBlock = section(`候选检索 (${item.candidates?.length || 0}) 与最终注入 (${injected.length}) 对比`);
      const diffGrid = el('div', 'candidate-diff-grid');
      for (const [rows, title, empty, fallback] of [
        [injected, '最终注入记忆', '本轮无注入记忆', '记忆'],
        [dropped, '未入选候选', '无未入选候选', '候选记忆'],
      ]) {
        const col = el('div', 'candidate-col');
        col.append(el('small', 'muted', `${title}（${rows.length} 条）`));
        if (!rows.length) col.append(el('p', 'muted', item.recall_evidence_state === 'missing' ? '召回证据缺失' : empty));
        for (const m of rows) {
          const row = el('div', 'candidate-row');
          const reason = rows === injected ? (m.layer ? '已注入 · ' + m.layer : '已注入')
            : m.drop_reason || '未记录未入选原因（证据缺失）';
          const score = m.score == null ? '' : ' · 相关度 ' + Number(m.score).toFixed(2);
          row.append(el('strong', '', m.title || m.memory_id || m.id || fallback), el('small', 'muted', reason + score));
          col.append(row);
        }
        diffGrid.append(col);
      }
      diffBlock.append(diffGrid);
      const secBlock = el('div', 'recall-section-block');
      const sections = item.prompt_sections || [];
      const estSum = sections.reduce((acc, s) => acc + Number(s.tokens || 0), 0);
      const secHead = el('div', 'veil-card-head');
      secHead.append(el('h4', '', 'Prompt 分区 Token 分布（发送前快照估算）'),
        el('small', 'muted', tk.actual_input != null
          ? `分区估算合计 ${estSum} tok · 上游实测输入 ${tk.actual_input} tok` : `分区估算合计 ${estSum} tok`));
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
          row.append(el('span', '', sec.label || sec.name || '分区'), track, el('span', 'prompt-sec-val', `${tok} tok`));
          secList.append(row);
        }
        secBlock.append(secList);
      } else {
        secBlock.append(el('p', 'muted', '该轮未记录 Prompt 分区明细'));
      }
      const det = el('details', 'tech-evidence');
      det.append(el('summary', '', '查看原始请求快照与追踪数据'), el('pre', 'diff-box', JSON.stringify(item, null, 2)));
      if (seq !== detailSeq) return;
      detailPane.replaceChildren(head, meta, metricStrip, chainBlock, diffBlock, secBlock, det);
    }

    split.append(listPane, detailPane);
    host.replaceChildren(filterBar, turnsError, trendCard, split, pager);
    await loadTurns();
  }

  function describeHealthPeriod(period) {
    const lines = [], samples = [];
    const hist = period.historical_state || {};
    if (period.state === 'incomplete' || ['incomplete', 'unavailable'].includes(period.status)) {
      lines.push({ text: '指定期间检查未完成，计数未统计。' });
      lines.push({ muted: true, text: '历史快照：本轮未完成，不判断有没有快照。' });
      return { lines, samples };
    }
    const growth = period.growth || {};
    lines.push({ text: `期间新增：记忆 ${growth.memories_created ?? 0} 条 · 事件 ${growth.events_created ?? 0} 个 · 阶段 ${growth.event_stages ?? 0} 个 · 版本 ${growth.versions ?? 0} 条 · 认知版本变更 ${growth.learned_context_changes ?? 0} 条` });
    lines.push({ text: `期间重复：${period.duplicates?.count ?? 0} 组 · 悬空引用：${period.dangling?.count ?? 0} 处 · 索引异常：${period.index_anomalies?.count ?? 0} 条` });
    const coverage = period.coverage || {};
    if (coverage.note) lines.push({ muted: true, text: `证据边界：${coverage.note}` });
    if (hist.available && hist.delta_known === false) {
      lines.push({ text: `历史快照：${hist.observations || 0} 次完整记录，变化未知。` });
      if (hist.limit) lines.push({ muted: true, text: hist.limit });
    } else if (hist.available) {
      const delta = hist.delta || {};
      lines.push({ text: `历史快照：${hist.observations || 0} 次 · 活跃记忆变化 ${delta.active_memories ?? '—'} · 事件变化 ${delta.events_total ?? '—'}` });
      lines.push({ muted: true, text: hist.limit || '快照只记录每日总量。' });
      if (hist.coverage === 'partial') lines.push({ muted: true, text: `快照覆盖不完整：${hist.reason || ''}` });
    } else {
      lines.push({ muted: true, text: '该时间段没有巡检历史快照；只报告有库内时间字段支持的期间变化，不推断当时整体健康状态。' });
    }
    for (const [key, label] of [['duplicates', '重复'], ['dangling', '悬空引用'], ['index_anomalies', '索引异常']]) {
      for (const ev of (period[key]?.evidences || []).slice(0, 4)) samples.push(`${label}｜${ev.label || ''}：${ev.note || ''}`);
    }
    return { lines, samples };
  }

  function validHealthSettings(settings) {
    return Boolean(settings && typeof settings === 'object'
      && typeof settings.enabled === 'boolean'
      && SCHEDULE_OPTIONS.some(([value]) => value === settings.schedule));
  }

  async function renderHealthWorkspace(host, req) {
    host.replaceChildren(el('p', '', '正在加载只读健康报告与巡检设置…'));
    const healthRes = await reqJson(req, '/api/brain/health');
    let healthSettings = healthRes.data?.settings;
    if (!healthRes.ok || !validHealthSettings(healthSettings)) {
      host.replaceChildren(renderEmptyState(
        healthRes.ok ? '巡检设置未能加载，已停止显示保存表单' : '暂时无法读取健康巡检数据',
        '为避免用默认值覆盖你的原配置，请检查后端服务后重新打开本页。'));
      return;
    }
    let healthSaveSeq = 0;
    let filterFrom = '', filterTo = '';

    function drawHealth(report) {
      const sum = report.summary || { status: 'good', status_label: '尚未运行检查', total_checks: 0, good_count: 0, warn_count: 0, error_count: 0 };
      const checks = report.checks || [];
      const healthWarnFlag = Boolean(sum.warn_count || sum.error_count);
      setHealthWarning(healthWarnFlag);
      const dot = document.getElementById('subnav-health-dot');
      if (dot) dot.hidden = !healthWarnFlag;
      const wrap = el('div', 'workspace-content');
      const banner = el('div', 'health-summary-banner');
      const lead = el('div', 'health-status-lead');
      const iconCls = healthWarnFlag ? 'warn' : 'good';
      const statusBadge = el('div', `health-status-icon ${iconCls}`);
      statusBadge.append(el('span', `health-badge-dot ${iconCls}`));
      const leadText = el('div');
      const scopeLabel = report.scope?.label || (report.from_date || report.to_date ? '全库当前 + 指定期间' : '全库当前');
      leadText.append(el('h3', '', sum.status_label || '状态正常'),
        el('small', '', `检查时间: ${formatTime(report.scanned_at)} · 耗时 ${report.duration_ms ?? 0}ms · 数据范围: ${scopeLabel} · 只读核验 · 零模型消耗`));
      lead.append(statusBadge, leadText);
      const scanBtn = btn('立即全面检查', 'primary sm');
      const copyReportBtn = btn('复制巡检报告', 'sm');
      const previewHealthBtn = btn('预览报告', 'sm');
      previewHealthBtn.hidden = true;
      const exportBtn = btn('导出脱敏报告', 'sm');
      const bannerMsg = el('small', '', '');
      const btnGroup = el('div', 'workspace-links');
      btnGroup.append(scanBtn, copyReportBtn, previewHealthBtn, exportBtn, bannerMsg);
      banner.append(lead, btnGroup);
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
      const stats = report.stats || {};
      const kpis = el('div', 'health-kpis');
      for (const [label, value] of [
        ['活跃记忆', stats.active_memories ?? '—'], ['事件故事', stats.events_total ?? '—'],
        ['向量索引', stats.vectors_total ?? '—'], ['通过项', sum.good_count ?? 0],
        ['需关注', (sum.warn_count ?? 0) + (sum.error_count ?? 0)],
      ]) {
        const box = el('div', 'health-kpi-item');
        box.append(el('small', '', label), el('strong', '', value));
        kpis.append(box);
      }
      const schedBar = el('div', 'veil-card');
      const schedHead = el('div', 'veil-card-head');
      schedHead.append(el('h3', '', '定期只读巡检设置'), pill('不修改任何记忆'));
      const controls = el('div', 'filter-bar');
      const enabledChk = document.createElement('input');
      enabledChk.type = 'checkbox';
      enabledChk.setAttribute('role', 'switch');
      enabledChk.setAttribute('aria-label', '启用定期巡检');
      const chkLabel = el('label', 'mcp-switch'), track = el('span', 'mcp-switch-track');
      track.setAttribute('aria-hidden', 'true');
      chkLabel.append(enabledChk, track);
      const schedSel = document.createElement('select');
      for (const [value, text] of SCHEDULE_OPTIONS) {
        const option = el('option', '', text);
        option.value = value;
        schedSel.append(option);
      }
      function syncSchedule(enabled, schedule) {
        const on = Boolean(enabled && schedule !== 'manual_only');
        enabledChk.checked = on;
        schedSel.value = on ? (schedule || 'daily_night') : 'manual_only';
        schedSel.disabled = !on;
      }
      syncSchedule(healthSettings.enabled, healthSettings.schedule);
      enabledChk.addEventListener('change', () => syncSchedule(
        enabledChk.checked, schedSel.value === 'manual_only' ? 'daily_night' : schedSel.value));
      schedSel.addEventListener('change', () => syncSchedule(schedSel.value !== 'manual_only', schedSel.value));
      const saveSchedBtn = btn('保存巡检设置', 'sm');
      const schedMsg = el('small', '', '');
      saveSchedBtn.addEventListener('click', async () => {
        const saveSeq = ++healthSaveSeq;
        saveSchedBtn.disabled = true;
        try {
          const res = await reqJson(req, '/api/brain/health/settings', {
            method: 'POST', headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ enabled: enabledChk.checked, schedule: schedSel.value }),
          });
          if (saveSeq !== healthSaveSeq) return;
          if (res.ok && validHealthSettings(res.data?.settings)) {
            healthSettings = res.data.settings;
            syncSchedule(healthSettings.enabled, healthSettings.schedule);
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
      controls.append(el('span', '', '启用定期巡检'), chkLabel, schedSel, saveSchedBtn, schedMsg);
      schedBar.append(schedHead, controls);
      const sorted = [...checks].sort((a, b) => {
        const score = c => (c.severity === 'error' ? 0 : c.severity === 'warn' ? 1 : 2);
        return score(a) - score(b);
      });
      const checksWrap = el('div', '');
      for (const chk of sorted) {
        const item = el('article', 'health-item');
        const cHead = el('div', 'veil-card-head');
        cHead.append(el('h3', '', chk.title || ''),
          pill(chk.status_label || (chk.severity === 'good' ? '正常' : '需关注'),
            chk.severity === 'good' ? 'good' : (chk.severity === 'error' ? 'danger' : 'warn')));
        item.append(cHead, el('p', '', chk.impact || ''));
        const tech = el('details', 'tech-evidence');
        if (chk.severity === 'warn' || chk.severity === 'error') tech.open = true;
        tech.append(el('summary', '', '查看检查依据与样本证据'));
        const kv = el('div', 'health-kv');
        kv.append(
          el('div', '', `检查对象：${chk.object || '记忆数据库'}`),
          el('div', '', `判断依据：${chk.basis || '—'}`),
          el('div', '', `数据来源：${chk.source || '主记忆库'}`),
          el('div', '', `可信度：${chk.confidence || '高可信'}`));
        const scopeNames = {
          current: '全库当前', 'current+range': '全库当前 + 指定期间', range: '指定期间',
          'range (all logs)': '日志当前窗口', 'current+retained-history': '当前进程 + 历史日志窗口',
        };
        kv.append(el('div', '', '数据范围：' + (scopeNames[chk.scope] || '全库当前')));
        tech.append(kv);
        if (Array.isArray(chk.evidences) && chk.evidences.length) {
          const evList = el('ul', 'model-list');
          for (const ev of chk.evidences) {
            const li = el('li', '', `${ev.label || ''}: ${ev.note || ''}${ev.basis ? `（依据：${ev.basis}）` : ''}`);
            if (ev.memId || ev.eventId) {
              const jump = btn(ev.memId ? '查看记忆' : '查看事件', 'sm ghost');
              jump.addEventListener('click', () => ev.memId
                ? window.veilWorkspace?.openMemory(ev.memId) : window.veilWorkspace?.openEvent(ev.eventId));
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
            method: 'POST', headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ from: filterFrom, to: filterTo }),
          });
          if (!res.ok || !res.data?.report) {
            bannerMsg.textContent = res.data?.error || '巡检失败，请稍后重试。';
            return;
          }
          drawHealth(res.data.report);
        } catch (err) {
          bannerMsg.textContent = err?.message || '巡检失败，请稍后重试。';
        } finally {
          btnEl.disabled = false;
          btnEl.textContent = defaultText;
        }
      };
      scanBtn.addEventListener('click', () => runScanWithRange(scanBtn, '立即全面检查'));
      rangeScanBtn.addEventListener('click', () => runScanWithRange(rangeScanBtn, '按日期范围巡检'));
      for (const [button, label, action] of [
        [copyReportBtn, '复制', async text => {
          lastHealthReportText = text;
          previewHealthBtn.hidden = false;
          const ok = await copyText(text);
          bannerMsg.textContent = ok ? '已复制脱敏巡检报告 ✓' : '已生成报告（点击预览报告查看）';
        }],
        [exportBtn, '导出', text => {
          downloadMarkdown(text, 'veil-brain-health-' + new Date().toISOString().slice(0, 10) + '.md');
          bannerMsg.textContent = '已导出脱敏报告。';
        }],
      ]) {
        button.addEventListener('click', async () => {
          button.disabled = true;
          try {
            const res = await reqJson(req, '/api/brain/health/export?format=markdown');
            const text = res.ok && typeof res.data?.text === 'string' && res.data.text;
            if (!text) { bannerMsg.textContent = label + '失败：后端没有返回报告正文。'; return; }
            await action(text);
          } catch (err) {
            bannerMsg.textContent = err?.message || label + '失败。';
          } finally {
            button.disabled = false;
          }
        });
      }
      previewHealthBtn.addEventListener('click', () => {
        if (!lastHealthReportText) return;
        openWorkspaceModal('健康巡检脱敏报告', '严格只读检查摘要', body => {
          body.append(el('pre', 'report-preview-box', lastHealthReportText));
        });
      });
      wrap.append(banner, rangeBar, ...(periodCard ? [periodCard] : []), kpis, schedBar, checksWrap);
      host.replaceChildren(wrap);
    }

    drawHealth(healthRes.data.report || {});
  }

  return {renderRecallWorkspace, renderHealthWorkspace};
};
