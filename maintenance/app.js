(() => {
  'use strict';

  const REPO = 'https://github.com/yecays-ai/veil-agent';
  const state = {
    repo: null, activity: null, health: null,
    range: 8, fileFilter: 'all', findingFilter: 'pending',
    week: null, moduleSearch: '', fileSearch: '', findingSearch: '',
  };
  const COLORS = {
    production: '#237a5b', tests: '#a87418', automation: '#3a5ccc',
    docs: '#7d8174', archive: '#c9c3b2',
  };
  const $ = (sel, root = document) => root.querySelector(sel);
  const $$ = (sel, root = document) => [...root.querySelectorAll(sel)];
  const nf = new Intl.NumberFormat('zh-CN');
  const dateFmt = new Intl.DateTimeFormat('zh-CN', { timeZone: 'Asia/Shanghai', month: '2-digit', day: '2-digit' });
  const stampFmt = new Intl.DateTimeFormat('zh-CN', {
    timeZone: 'Asia/Shanghai', year: 'numeric', month: '2-digit', day: '2-digit',
    hour: '2-digit', minute: '2-digit', hour12: false,
  });

  function h(value) {
    return String(value ?? '').replace(/[&<>"']/g, (ch) => ({
      '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;',
    }[ch]));
  }
  function num(value) { return value == null ? '—' : nf.format(value); }
  function signed(value) {
    if (value == null) return '—';
    if (value === 0) return '0';
    return `${value > 0 ? '+' : '−'}${nf.format(Math.abs(value))}`;
  }
  function deltaClass(value) {
    if (value == null || value === 0) return 'subtle';
    return value > 0 ? 'pos' : 'neg';
  }
  function pct(value, total) {
    return total ? Math.max(1, Math.round(value / total * 100)) : 0;
  }
  function stamp(value) {
    if (!value) return '未记录';
    const date = new Date(value);
    return Number.isNaN(date.getTime()) ? '未记录' : stampFmt.format(date);
  }
  function shortDate(value) {
    if (!value) return '—';
    const date = new Date(value);
    return Number.isNaN(date.getTime()) ? '—' : dateFmt.format(date);
  }
  function sourceUrl(revision, path, line = 1) {
    const encoded = String(path).split('/').map(encodeURIComponent).join('/');
    return `${REPO}/blob/${encodeURIComponent(revision || 'main')}/${encoded}#L${line || 1}`;
  }
  function kindLabel(kind) {
    return { error: '实际错误', potential: '待复核', advice: '维护建议' }[kind] || kind;
  }
  function statusLabel(tool) {
    return { ok: '完成', error: '失败', unavailable: '未安装' }[tool.status] || tool.status;
  }
  function statusClass(tool) {
    return tool.status === 'ok' ? '' : (tool.status === 'unavailable' ? 'warn' : 'bad');
  }
  function empty(text) { return `<p class="empty-small">${h(text)}</p>`; }
  function listError(target, message) {
    target.innerHTML = `<div class="notice error">${h(message)}</div>`;
  }

  async function getJson(path) {
    const response = await fetch(path, { cache: 'no-store' });
    if (!response.ok) throw new Error(`${path} 读取失败（HTTP ${response.status}）`);
    return response.json();
  }

  function notices() {
    const messages = [];
    if (!state.activity) messages.push('GitHub 活动数据没有生成，PR / CI 区域显示为不可用，不会当作零。');
    else if (state.activity.history_status === 'unavailable') messages.push('GitHub Actions 历史读取失败，CI 耗时显示为不可用。');
    else if (state.activity.history_status === 'partial') messages.push('CI 历史不完整，耗时只统计已读取的样本。');
    else if ((state.activity.activity?.errors || []).length) messages.push('部分 PR / CI 状态未能从 GitHub 读取。');
    if (!state.health) messages.push('体检数据没有生成，体检页不会显示为 0 个问题。');
    else if ((state.health.summary?.failed_tools || []).length) messages.push('有体检工具未执行或失败；结果区会明确标出，不按零问题处理。');
    const el = $('#global-notice');
    if (!messages.length) { el.hidden = true; return; }
    el.hidden = false;
    el.className = 'notice';
    el.innerHTML = messages.map((m) => `<div>· ${h(m)}</div>`).join('');
  }

  function renderHeader() {
    const repo = state.repo;
    const revision = repo.revision || {};
    $('#data-stamp').textContent = `数据截至 ${stamp(repo.generated_at)} · ${revision.short || '—'}`;
    const link = `${REPO}/commit/${revision.hash || ''}`;
    $('#github-link').href = link;
    $('#hero-commit').innerHTML = `
      <span class="mini-label">当前统计 · ${h(stamp(repo.generated_at))}</span>
      <strong>${h(revision.short || '—')}</strong>
      <span>${h(revision.subject || '提交说明未读取')}</span>
      <span>${h(stamp(revision.date))}</span>`;
  }

  function renderOverview() {
    const repo = state.repo;
    const totals = repo.totals || {};
    const values = {
      code: num(totals.code_lines),
      production: num(totals.production_lines),
      tests: num(totals.test_lines),
      docs: num(totals.doc_lines),
    };
    Object.entries(values).forEach(([key, value]) => { $(`[data-metric="${key}"]`).textContent = value; });
    $('[data-note="production"]').textContent = `${num(totals.production_files)} 个文件 · 不含测试与生成文件`;
    $('[data-note="tests"]').textContent = `${num(totals.test_files)} 个文件 · 测试不计入生产体积`;
    $('[data-note="docs"]').textContent = `${num(totals.doc_files)} 个文件 · 历史归档 ${num(totals.archive_lines)} 行`;

    const week = repo.week || {};
    $('#week-range').textContent = `${week.start || '—'} → ${week.end || '—'}`;
    $('#week-added').textContent = week.added == null ? '—' : `+${num(week.added)}`;
    $('#week-deleted').textContent = week.deleted == null ? '—' : `−${num(week.deleted)}`;
    const net = $('#week-net');
    net.textContent = signed(week.net);
    net.className = deltaClass(week.net);
    const productionNet = $('#week-production-net');
    productionNet.textContent = signed(week.production_net);
    productionNet.className = deltaClass(week.production_net);
    $('#week-caption').textContent = week.net == null
      ? '当前区间没有可用的对比基线；不补零、不估算。'
      : '新增/删除是所有统计类别的物理行变化；生产代码净增减单列，避免文档变化掩盖代码变化。';

    renderStack();
    renderWatch();
    renderHealthBrief();
    renderActivity();
    renderMethod();
    drawSizeChart();
  }

  function renderStack() {
    const categories = state.repo.categories || [];
    const total = categories.reduce((sum, item) => sum + item.lines, 0);
    $('#stack-bar').innerHTML = categories.map((item) =>
      `<span style="width:${pct(item.lines, total)}%;background:${COLORS[item.id] || '#999'}" title="${h(item.label)} ${num(item.lines)} 行"></span>`).join('');
    $('#category-list').innerHTML = categories.map((item) => `
      <div class="category-row">
        <span>${h(item.label)}</span>
        <span class="bar"><i style="width:${pct(item.lines, total)}%;background:${COLORS[item.id] || '#999'}"></i></span>
        <span class="value">${num(item.lines)} 行 <em class="${deltaClass(item.delta_7d)}">${signed(item.delta_7d)}</em></span>
      </div>`).join('');
    $('#category-note').textContent = '历史工单与报告单列，不计入生产代码；生成文件、第三方资源与锁文件不计入。';
  }

  function watchItem(dot, title, detail) {
    return `<div class="watch-item"><span class="dot ${dot}"></span><div><strong>${h(title)}</strong><p>${h(detail)}</p></div></div>`;
  }

  function renderWatch() {
    const repo = state.repo;
    const items = [];
    (repo.shrink_watch || []).slice(0, 2).forEach((row) => items.push(watchItem('',
      `文件在缩，${row.module_label} 没缩`,
      `${row.path} ${signed(row.delta_7d)} 行，所属模块 ${signed(row.module_delta_7d)} 行。`)));
    (repo.growing_modules || []).slice(0, 2).forEach((row) => items.push(watchItem('amber',
      `${row.label} 持续增长`, `滚动 7 天 ${signed(row.delta_7d)} 行，滚动 28 天 ${signed(row.delta_28d)} 行。`)));
    (repo.growing_files || []).slice(0, 1).forEach((row) => items.push(watchItem('amber',
      '单个文件也在长', `${row.path} 滚动 7 天 ${signed(row.delta_7d)} 行。`)));
    const healthy = (repo.large_files || []).filter((row) => row.delta_7d < 0).length;
    if (healthy) items.push(watchItem('good', `${healthy} 个大文件在缩小`, '仍需结合所属模块看，避免把拆分当成瘦身。'));
    $('#watch-list').innerHTML = items.length ? items.slice(0, 5).join('') : empty('本周没有明显增长或搬运信号。');
  }

  function renderHealthBrief() {
    const health = state.health;
    const box = $('#health-brief');
    if (!health) { box.innerHTML = empty('尚未生成体检数据。'); return; }
    const counts = health.summary?.by_kind || {};
    const failed = health.summary?.failed_tools || [];
    const pending = pendingCodeql();
    box.innerHTML = `
      <div><strong class="not-covered">${counts.error == null ? '未覆盖' : num(counts.error)}</strong><span>实际错误</span></div>
      <div><strong class="${pending == null ? 'not-covered' : ''}">${pending == null ? '未完成' : num(pending)}</strong><span>待复核线索</span></div>
      <p class="fineprint" style="grid-column:1/-1">${failed.length ? `未完成工具：${h(failed.join('、'))}` : `${h(stamp(health.generated_at))}`}</p>`;
  }

  function renderActivity() {
    const body = $('#activity-body');
    const stateEl = $('#activity-state');
    const activity = state.activity;
    const data = activity?.activity;
    if (!activity || !data) {
      stateEl.className = 'status-pill neutral'; stateEl.textContent = '不可用'; body.innerHTML = empty('没有读取到 GitHub 活动数据。'); return;
    }
    const latest = data.latest_tests;
    stateEl.className = 'status-pill ' + (latest?.conclusion === 'success' ? '' : (latest?.conclusion ? 'bad' : 'neutral'));
    stateEl.textContent = latest?.conclusion === 'success' ? '产品测试通过' : (latest?.conclusion ? '产品测试未通过' : '状态未知');
    const merged = data.recent_merged || [];
    const open = data.open_prs || [];
    const errors = data.errors || [];
    body.innerHTML = `
      <p class="fineprint">采集于 ${h(stamp(activity.generated_at))} · 非实时</p>
      ${latest ? `<div class="activity-top"><span class="status-pill ${latest.conclusion === 'success' ? '' : 'bad'}">${h(latest.conclusion || latest.status || '未知')}</span><strong>产品测试 · ${h(latest.name || 'Tests')}</strong><span class="muted">${h(shortDate(latest.created_at))}</span></div>` : `<div class="activity-top"><span class="status-pill neutral">未读取</span><strong>产品测试</strong></div>`}
      ${errors.length ? `<div class="notice inline">${errors.map((e) => h(e)).join(' · ')}</div>` : ''}
      <div><span class="section-kicker">待合并 PR · ${open.length}</span>
        ${open.length ? `<ul class="pr-list">${open.slice(0, 3).map((pr) => `<li><span class="num">#${h(pr.number)}</span><a href="${h(pr.url)}" target="_blank" rel="noreferrer">${h(pr.title)}</a></li>`).join('')}</ul>` : empty('当前没有待合并 PR。')}
      </div>
      <div><span class="section-kicker">最近合入</span>
        ${merged.length ? `<ul class="pr-list">${merged.slice(0, 3).map((pr) => `<li><span class="num">#${h(pr.number)}</span><a href="${h(pr.url)}" target="_blank" rel="noreferrer">${h(pr.title)}</a></li>`).join('')}</ul>` : empty('未读取到合入记录。')}
      </div>`;
  }

  function renderMethod() {
    const m = state.repo.methodology || {};
    const items = [
      ['生产代码', m.code || '生产代码、测试与维护脚本分开统计。'],
      ['统计单位', m.line_unit || '按 Git 跟踪文本文件的物理行统计。'],
      ['排除项', m.excludes || '生成文件、第三方资源与锁文件不计入。'],
      ['历史重建', m.history || '按第一父提交重建，缺失周不补。'],
      ['目录重构', m.structure || '跨目录重构只比较总体积，不把“新模块”当新增代码。'],
      ['文档口径', m.archive || '历史工单与报告单列。'],
      ['只读边界', '本页只读取 Git 与 GitHub API；不访问 Peter 的 data/peter、记忆、聊天或密钥。'],
    ];
    $('#method-grid').innerHTML = items.map(([title, text]) =>
      `<div><strong>${h(title)}</strong><p>${h(text)}</p></div>`).join('');
  }

  // ---- SVG charts ----
  function linePath(points) {
    return points.map((point, index) => `${index ? 'L' : 'M'}${point[0].toFixed(1)},${point[1].toFixed(1)}`).join(' ');
  }
  function chartFrame(svg, { width = 900, height = 330, left = 56, right = 18, top = 22, bottom = 42 } = {}) {
    svg.setAttribute('viewBox', `0 0 ${width} ${height}`);
    return { width, height, left, right, top, bottom, innerW: width - left - right, innerH: height - top - bottom };
  }
  function chartText(x, y, text, cls = '') {
    return `<text x="${x}" y="${y}" class="chart-label ${cls}">${h(text)}</text>`;
  }
  function renderAxes(svg, frame, maxValue, ySteps = 4, formatter = (value) => `${Math.round(value / 1000)}k`) {
    let out = '';
    for (let i = 0; i <= ySteps; i += 1) {
      const value = maxValue * i / ySteps;
      const y = frame.top + frame.innerH - frame.innerH * i / ySteps;
      out += `<line x1="${frame.left}" x2="${frame.width - frame.right}" y1="${y}" y2="${y}" class="chart-grid"/>`;
      out += chartText(frame.left - 10, y + 3, formatter(value), 'chart-y');
    }
    return out;
  }

  function drawSizeChart() {
    const svg = $('#size-chart');
    if (!svg || !state.repo) return;
    const compact = window.innerWidth < 720;
    const frame = chartFrame(svg, {
      height: compact ? 420 : 330,
      left: compact ? 66 : 56,
      right: compact ? 12 : 18,
      top: 26,
      bottom: compact ? 54 : 42,
    });
    const series = state.repo.series || [];
    const selected = series.slice(state.range === 'all' ? 0 : -state.range);
    if (!selected.length) {
      svg.innerHTML = `<text x="450" y="160" text-anchor="middle" class="chart-empty">还没有可用的周数据</text>`;
      return;
    }
    const keys = ['production', 'tests', 'docs'];
    const max = Math.max(...selected.flatMap((point) => keys.map((key) => point.categories?.[key]?.lines || 0)));
    const maxValue = Math.max(1000, Math.ceil(max / 10000) * 10000);
    let out = `<defs><linearGradient id="area-production" x1="0" y1="0" x2="0" y2="1">
      <stop offset="0" stop-color="${COLORS.production}" stop-opacity=".17"/>
      <stop offset="1" stop-color="${COLORS.production}" stop-opacity="0"/>
    </linearGradient></defs>`;
    out += renderAxes(svg, frame, maxValue);
    const xAt = (index) => frame.left + (selected.length === 1 ? frame.innerW / 2 : frame.innerW * index / (selected.length - 1));
    const yAt = (value) => frame.top + frame.innerH - frame.innerH * (value || 0) / maxValue;
    const step = Math.ceil(selected.length / 6);
    selected.forEach((point, index) => {
      if (index % step === 0 || index === selected.length - 1) {
        out += chartText(xAt(index), frame.height - 15, shortDate(point.start), 'chart-x');
      }
    });
    keys.forEach((key) => {
      const points = selected.map((point, index) => [xAt(index), yAt(point.categories?.[key]?.lines || 0)]);
      if (key === 'production') {
        const area = `${linePath(points)} L${points[points.length - 1][0]},${frame.top + frame.innerH} L${points[0][0]},${frame.top + frame.innerH} Z`;
        out += `<path d="${area}" fill="url(#area-production)"/>`;
      }
      out += `<path d="${linePath(points)}" fill="none" stroke="${COLORS[key]}" stroke-width="${key === 'production' ? 2.4 : 1.6}" stroke-linejoin="round" stroke-linecap="round" vector-effect="non-scaling-stroke" ${key === 'docs' ? 'stroke-dasharray="5 4"' : ''}/>`;
      points.forEach(([x, y], index) => {
        out += `<circle data-chart-dot="${key}" data-index="${index}" cx="${x}" cy="${y}" r="${key === 'production' ? 3 : 2.2}" fill="${COLORS[key]}" stroke="#fbfaf5" stroke-width="1.5"/>`;
      });
    });
    out += `<rect data-chart-hit="1" x="${frame.left}" y="${frame.top}" width="${frame.innerW}" height="${frame.innerH}" fill="transparent"/>`;
    svg.innerHTML = out;
    const hit = $('[data-chart-hit]', svg);
    const tooltip = $('#chart-tooltip');
    const wrap = svg.parentElement;
    const hide = () => { tooltip.hidden = true; $$('[data-chart-dot]', svg).forEach((dot) => dot.setAttribute('r', dot.dataset.chartDot === 'production' ? 3 : 2.2)); };
    hit.addEventListener('pointermove', (event) => {
      const rect = svg.getBoundingClientRect();
      const x = (event.clientX - rect.left) / rect.width * frame.width;
      const ratio = Math.min(1, Math.max(0, (x - frame.left) / frame.innerW));
      const index = Math.round(ratio * (selected.length - 1));
      const point = selected[index];
      const px = (xAt(index) / frame.width) * rect.width;
      const py = (yAt(point.categories?.production?.lines || 0) / frame.height) * rect.height;
      tooltip.hidden = false;
      tooltip.style.left = `${px}px`;
      tooltip.style.top = `${py}px`;
      tooltip.innerHTML = `<strong>${h(point.week)} · ${h(point.commit?.short || '')}</strong>
        生产 ${num(point.categories?.production?.lines)}<br>测试 ${num(point.categories?.tests?.lines)}<br>文档 ${num(point.categories?.docs?.lines)}
        <br>周净变化 ${signed(point.net)}`;
      $$('[data-chart-dot]', svg).forEach((dot) => dot.setAttribute('r', Number(dot.dataset.index) === index && dot.dataset.chartDot === 'production' ? 5 : (dot.dataset.chartDot === 'production' ? 3 : 2.2)));
    });
    hit.addEventListener('pointerleave', hide);
    wrap.addEventListener('pointerleave', hide);
  }

  // ---- architecture ----
  function renderArchitecture() {
    const repo = state.repo;
    const totals = repo.totals || {};
    $('#arch-aside').innerHTML = `生产 ${num(totals.production_lines)} 行 · ${num(totals.production_files)} 文件<br>滚动 7 天 ${signed(state.repo.rolling_7d?.production_net)} 行`;
    renderModules();
    renderFiles();
    renderComplexity();
    const shrink = $('#shrink-watch');
    shrink.innerHTML = (repo.shrink_watch || []).length
      ? repo.shrink_watch.map((row) => watchItem('', row.path,
        `${signed(row.delta_7d)} 行，但 ${row.module_label} 整体 ${signed(row.module_delta_7d)} 行。`)).join('')
      : empty('没有发现“单文件缩小、模块没缩小”的模式。');
    const growth = $('#growth-list');
    const growthItems = (repo.growing_modules || []).map((row) => watchItem('amber', row.label,
      `滚动 7 天 ${signed(row.delta_7d)} 行 · 滚动 28 天 ${signed(row.delta_28d)} 行。`));
    growth.innerHTML = growthItems.length ? growthItems.join('') : empty('没有模块在滚动 7 天和 28 天同时增长。');
  }

  function renderModules() {
    const rows = state.repo.modules || [];
    const max = Math.max(1, ...rows.map((row) => row.lines));
    const query = state.moduleSearch.toLowerCase();
    const filtered = rows.filter((row) => `${row.label} ${row.id}`.toLowerCase().includes(query));
    $('#module-table tbody').innerHTML = filtered.map((row) => `
      <tr>
        <td><strong>${h(row.label)}</strong><div class="subtle">${h(row.id)}</div></td>
        <td class="num">${num(row.lines)}</td>
        <td class="num">${num(row.files)}</td>
        <td class="num"><span class="delta-chip ${deltaClass(row.delta_7d)}">${signed(row.delta_7d)}</span></td>
        <td class="num">${row.delta_28d == null ? '<span class="subtle">新模块</span>' : `<span class="delta-chip ${deltaClass(row.delta_28d)}">${signed(row.delta_28d)}</span>`}</td>
        <td class="wide"><span class="mini-bar"><i style="width:${pct(row.lines, max)}%;background:${row.delta_7d > 0 ? 'var(--coral)' : 'var(--green)'}"></i></span></td>
      </tr>`).join('') || `<tr><td colspan="6">${empty('没有匹配的模块。')}</td></tr>`;
  }

  function renderFiles() {
    const rows = state.repo.large_files || [];
    const query = state.fileSearch.toLowerCase();
    const filtered = rows.filter((row) => (state.fileFilter === 'all' || row.category === state.fileFilter)
      && row.path.toLowerCase().includes(query));
    $('#file-table tbody').innerHTML = filtered.map((row) => `
      <tr>
        <td class="path"><a href="${h(sourceUrl(state.repo.revision?.hash, row.path))}" target="_blank" rel="noreferrer">${h(row.path)}</a></td>
        <td><span class="kind-badge ${row.category === 'tests' ? 'potential' : 'advice'}">${row.category === 'tests' ? '测试' : '生产'}</span></td>
        <td class="num">${num(row.lines)}</td>
        <td class="num"><span class="delta-chip ${deltaClass(row.delta_7d)}">${signed(row.delta_7d)}</span></td>
        <td class="num">${row.delta_28d == null ? '<span class="subtle">新文件</span>' : `<span class="delta-chip ${deltaClass(row.delta_28d)}">${signed(row.delta_28d)}</span>`}</td>
        <td class="subtle">${h(row.module_label || '—')}</td>
      </tr>`).join('') || `<tr><td colspan="6">${empty('没有匹配的文件。')}</td></tr>`;
    $$('#view-architecture [data-file-filter]').forEach((button) => {
      button.classList.toggle('is-active', button.dataset.fileFilter === state.fileFilter);
    });
  }

  function renderComplexity() {
    const health = state.health;
    const radon = health?.tools?.find((tool) => tool.id === 'radon');
    const box = $('#complexity-list');
    if (!radon) { box.innerHTML = empty('Radon 结果不可用：体检尚未运行。'); $('#complexity-hint').textContent = '未运行'; return; }
    if (radon.status !== 'ok') {
      box.innerHTML = `<div class="notice error">Radon ${h(statusLabel(radon))}：${h(radon.note)}</div>`;
      $('#complexity-hint').textContent = '未完成'; return;
    }
    $('#complexity-hint').textContent = `采集 ${num(radon.raw_count)} 个 D–F 函数 · 只排行`;
    box.innerHTML = (radon.findings || []).slice(0, 10).map((item) => `
      <div class="finding-row">
        <span class="rank">${h(item.rank || '?')}</span>
        <div><h3><a href="${h(sourceUrl(health.revision, item.path, item.line))}" target="_blank" rel="noreferrer">${h(item.symbol || item.path)}</a></h3>
        <p>${h(item.path)}:${h(item.line)} · ${h(item.message)} · ${h(item.length)} 行</p></div>
      </div>`).join('') || empty('Radon 没有达到 D–F 的函数。');
  }

  // ---- health ----
  function renderHealth() {
    const health = state.health;
    const toolGrid = $('#tool-grid');
    if (!health) {
      toolGrid.innerHTML = `<div class="notice error" style="grid-column:1/-1">体检数据没有生成，可能因为扫描尚未运行或失败。这里不会显示“0 个问题”。</div>`;
      $('#scan-aside').textContent = '未生成';
      $('#count-error').textContent = '未覆盖';
      $('#count-potential').textContent = '—';
      $('#change-summary').textContent = '—';
      $('#finding-table tbody').innerHTML = `<tr><td colspan="5">${empty('没有可展示的体检结果。')}</td></tr>`;
      return;
    }
    const tools = health.tools || [];
    $('#scan-aside').innerHTML = `${h(stamp(health.generated_at))}<br>扫描 commit ${h((health.revision || '').slice(0, 12))}`;
    toolGrid.innerHTML = tools.map((tool) => `
      <article class="tool-card ${tool.status === 'ok' ? '' : 'error'}">
        <div class="tool-card-head"><h3>${h(tool.name)}</h3><span class="status-pill ${statusClass(tool)}">${h(statusLabel(tool))}</span></div>
        <div class="tool-meta"><span>${h(tool.version || '版本未知')}</span><span>${tool.status === 'ok' ? num(tool.id === 'codeql' ? tool.findings.length : tool.raw_count) + (tool.id === 'codeql' ? ' 条扫描命中' : ' 条') : '—'}</span><span>${tool.duration_seconds == null ? '—' : `${h(tool.duration_seconds)} 秒`}</span></div>
        <p>${h(tool.note || '')}</p>
      </article>`).join('');
    const counts = health.summary?.by_kind || {};
    $('#count-error').textContent = counts.error == null ? '未覆盖' : num(counts.error);
    $('#count-error').className = counts.error == null ? 'not-covered' : '';
    const pending = pendingCodeql();
    $('#count-potential').textContent = pending == null ? '未完成' : num(pending);
    $('#count-potential').className = pending == null ? 'not-covered' : '';
    renderChanges();
    renderFindings();
    renderCoverage();
    renderScanHistory();
  }

  function changeItem(item, revision) {
    const label = `${h(item.path)}:${h(item.line)}`;
    return revision
      ? `<a class="change-item path" href="${h(sourceUrl(revision, item.path, item.line))}" target="_blank" rel="noreferrer">${label}</a>`
      : `<span class="change-item path">${label}</span>`;
  }

  function renderChanges() {
    const changes = state.health.changes || {};
    const summary = $('#change-summary');
    const banner = $('#change-banner');
    if ((changes.not_compared || []).includes('vulture')) {
      summary.textContent = 'Vulture 未完成';
      banner.hidden = false;
      banner.className = 'notice inline';
      banner.textContent = '本次不判断新增、仍存在或已消失。';
      $('#change-grid').innerHTML = '';
      return;
    }
    if (changes.status === 'baseline') {
      summary.textContent = '首次 Vulture 基线';
      banner.hidden = false;
      banner.className = 'notice inline';
      banner.textContent = changes.message || '首次采集，只建立 Vulture 基线。';
      $('#change-grid').innerHTML = `
        <div class="change-col"><h3>新增 <strong>—</strong></h3>${empty('首次基线，不计算新增。')}</div>
        <div class="change-col"><h3>仍存在 <strong>${num(changes.persisting?.length)}</strong></h3>${empty('这些是本次 Vulture 基线中的全部发现。')}</div>
        <div class="change-col"><h3>已消失 <strong>—</strong></h3>${empty('首次基线，不计算消失。')}</div>`;
      return;
    }
    summary.textContent = '对比上一次成功扫描 · Vulture';
    banner.hidden = true;
    const newItems = (changes.new || []).slice(0, 8);
    const resolved = (changes.resolved || []).slice(0, 8);
    $('#change-grid').innerHTML = `
      <div class="change-col"><h3>新增 <strong>${num(changes.new?.length)}</strong></h3>${newItems.length ? newItems.map((item) => changeItem(item, state.health.revision)).join('') : empty('没有新增。')}</div>
      <div class="change-col"><h3>仍存在 <strong>${num(changes.persisting?.length)}</strong></h3>${empty('仍存在项已包含在下方明细中。')}</div>
      <div class="change-col"><h3>已消失 <strong>${num(changes.resolved?.length)}</strong></h3>${resolved.length ? resolved.map((item) => changeItem(item, changes.previous_revision)).join('') : empty('没有消失。')}</div>`;
  }

  function allFindings() {
    return (state.health?.tools || []).flatMap((tool) => tool.status === 'ok' ? tool.findings || [] : []);
  }

  function pendingCodeql() {
    const scan = state.health?.tools?.find((tool) => tool.id === 'codeql' && tool.status === 'ok');
    return scan ? scan.findings.filter(needsReview).length : null;
  }

  function needsReview(finding) {
    return finding.kind === 'error'
      || (finding.tool === 'codeql' && !['deferred', 'dismissed'].includes(finding.review));
  }

  function renderFindings() {
    const table = $('#finding-table tbody');
    const health = state.health;
    if (!health) { table.innerHTML = `<tr><td colspan="5">${empty('没有结果。')}</td></tr>`; return; }
    const query = state.findingSearch.toLowerCase();
    const filter = state.findingFilter;
    const findings = allFindings().filter((finding) => (filter === 'all'
      || (filter === 'pending' ? needsReview(finding)
        : filter === 'advice' ? finding.kind === 'advice' : finding.review === filter))
      && `${finding.path} ${finding.message} ${finding.rule}`.toLowerCase().includes(query));
    table.innerHTML = findings.map((finding) => `
      <tr class="clickable" data-href="${h(sourceUrl(health.revision, finding.path, finding.line))}">
        <td><span class="kind-badge ${h(finding.kind)}">${h(({ deferred: '已审暂缓', dismissed: '已审排除' })[finding.review] || kindLabel(finding.kind))}</span></td>
        <td><span class="tool-badge">${h(finding.tool_name || finding.tool)}</span></td>
        <td class="path">${h(finding.path)}</td>
        <td class="num">${h(finding.line)}</td>
        <td>${h(finding.message)}</td>
      </tr>`).join('') || `<tr><td colspan="5">${empty('这个筛选下没有记录。扫描状态见上方。')}</td></tr>`;
    $$('#finding-table tr[data-href]').forEach((row) => row.addEventListener('click', () => window.open(row.dataset.href, '_blank', 'noopener')));
    $$('#finding-filters button').forEach((button) => button.classList.toggle('is-active', button.dataset.findingFilter === state.findingFilter));
    const failed = (health.summary?.failed_tools || []);
    $('#finding-note').textContent = failed.length
      ? `未完成工具：${failed.join('、')}。它们的发现不会按 0 条展示；Vulture 未完成时不判断消失。`
      : '默认只列待复核；已审记录和维护建议可切换查看。点击行可直接打开 GitHub 源码。';
  }

  function renderCoverage() {
    const coverage = state.health.coverage || {};
    const failed = state.health.summary?.failed_tools || [];
    const rows = [
      ['实际错误', coverage.errors || '错误类判定仍由既有测试与 CI 负责。'],
      ['安全', coverage.security || '沿用现有密钥扫描与依赖审计，不新增门禁。'],
      ['未完成工具', failed.length ? failed.join('、') : '本次没有工具失败或未安装。'],
      ['误报边界', 'CodeQL 的线索需复核；Vulture 和 Radon 只供维护参考。'],
    ];
    $('#coverage-notes').innerHTML = rows.map(([title, text]) =>
      `<div class="note-row"><strong>${h(title)}</strong><span>${h(text)}</span></div>`).join('');
  }

  function renderScanHistory() {
    const history = state.health.history || [];
    const box = $('#scan-history');
    if (!history.length) { box.innerHTML = empty('暂无历史体检摘要。'); return; }
    box.innerHTML = [...history].reverse().slice(0, 8).map((item) => {
      const tools = item.tool_counts || {};
      return `<div class="timeline-item"><strong>${h(item.week || '—')} · ${num(item.finding_total)} 条</strong>
      <span>${h(stamp(item.generated_at))} · Vulture ${tools.vulture == null ? '—' : num(tools.vulture)} · Radon ${tools.radon == null ? '—' : num(tools.radon)} 个 D–F · CodeQL ${item.counts?.potential == null ? '—' : num(item.counts.potential)} 条扫描命中 · ${(item.failed_tools || []).length ? `未完成 ${h(item.failed_tools.join('、'))}` : '工具均完成'}</span></div>`;
    }).join('');
  }

  // ---- weekly ----
  function weekMap() {
    const map = new Map();
    (state.repo.series || []).forEach((item) => map.set(item.week, { ...item, ci: null, scan: null }));
    (state.activity?.weeks || []).forEach((item) => {
      const existing = map.get(item.week) || { week: item.week, categories: {}, large_files: [], top_changes: [] };
      existing.ci = item;
      map.set(item.week, existing);
    });
    (state.health?.history || []).forEach((item) => {
      const existing = map.get(item.week) || { week: item.week, categories: {}, large_files: [], top_changes: [] };
      existing.scan = item;
      map.set(item.week, existing);
    });
    return [...map.values()].sort((a, b) => b.week.localeCompare(a.week));
  }

  function renderWeekly() {
    const weeks = weekMap();
    const index = $('#week-index');
    if (!weeks.length) {
      index.innerHTML = empty('没有可用的周数据。');
      $('#week-detail').innerHTML = '';
      $('#weekly-aside').textContent = '无历史';
      return;
    }
    if (!state.week || !weeks.some((item) => item.week === state.week)) state.week = weeks[0].week;
    index.innerHTML = weeks.map((item) => `
      <button class="week-button ${item.week === state.week ? 'is-active' : ''}" data-week="${h(item.week)}">
        <strong>${h(item.week)}</strong><span>${h(item.start ? `${item.start} → ${item.end}` : 'CI / 体检记录')} · 净 ${signed(item.net)}</span>
      </button>`).join('');
    $$('.week-button', index).forEach((button) => button.addEventListener('click', () => {
      state.week = button.dataset.week;
      renderWeekly();
    }));
    const week = weeks.find((item) => item.week === state.week);
    $('#weekly-aside').innerHTML = `${weeks.length} 个有记录的周<br>Git 历史重建 + GitHub API`;
    renderWeekDetail(week);
    drawCiChart();
  }

  function renderWeekDetail(week) {
    const box = $('#week-detail');
    const revision = week.commit?.hash || state.repo.revision?.hash;
    const production = week.categories?.production?.lines;
    const tests = week.categories?.tests?.lines;
    const scan = week.scan;
    const ci = week.ci?.modes || {};
    const modes = Object.entries(ci);
    box.innerHTML = `
      <section class="card">
        <div class="week-hero">
          <div><span class="section-kicker">周快照</span><h2>${h(week.week)}</h2>
            <p>${h(week.start || '—')} → ${h(week.end || '—')} · ${h(week.commit?.short || '')} ${h(week.commit?.subject || '')}</p>
          </div>
          <div class="week-stat-grid">
            <div><span>生产代码</span><strong>${num(production)}</strong></div>
            <div><span>测试代码</span><strong>${num(tests)}</strong></div>
            <div><span>本周新增</span><strong class="pos">${week.added == null ? '—' : `+${num(week.added)}`}</strong></div>
            <div><span>本周删除</span><strong class="neg">${week.deleted == null ? '—' : `−${num(week.deleted)}`}</strong></div>
            <div><span>净变化</span><strong class="${deltaClass(week.net)}">${signed(week.net)}</strong></div>
            <div><span>待复核线索</span><strong>${scan?.pending_codeql == null ? '—' : num(scan.pending_codeql)}</strong></div>
          </div>
        </div>
      </section>
      <section class="card">
        <div class="week-columns">
          <div><h3>大文件快照</h3>${(week.large_files || []).length
            ? week.large_files.map((file) => `<div class="file-mini"><a class="path" href="${h(sourceUrl(revision, file.path))}" target="_blank" rel="noreferrer">${h(file.path)}</a><span>${num(file.lines)} 行</span></div>`).join('')
            : empty('这一周没有记录到大文件快照。')}</div>
          <div><h3>变化最大的文件</h3>${(week.top_changes || []).length
            ? week.top_changes.map((file) => `<div class="file-mini"><span class="path">${h(file.path)}</span><span class="${deltaClass(file.net)}">${signed(file.net)}</span></div>`).join('')
            : empty('这一周没有文件级变化记录。')}</div>
        </div>
      </section>
      <section class="card">
        <div class="week-columns">
          <div><h3>CI 耗时</h3>${modes.length ? modes.map(([mode, item]) => `
            <div class="file-mini"><span>${h(mode)} · ${num(item.samples)} 个样本</span><span>等待 ${(item.wait_median_seconds / 60).toFixed(1)} 分 / 机器 ${(item.usage_median_seconds / 60).toFixed(1)} 分</span></div>`).join('')
            : empty('这一周没有可用的 Windows 回归样本。')}</div>
          <div><h3>体检摘要</h3>${scan ? `<div class="week-scan-summary">
              <span>待复核 ${num(scan.pending_codeql)}</span>
              <span>${(scan.failed_tools || []).length ? `未完成 ${h(scan.failed_tools.join('、'))}` : '工具均完成'}</span></div>
              <p class="fineprint">${h(stamp(scan.generated_at))} · ${h((scan.revision || '').slice(0, 12))}</p>`
            : empty('这一周没有运行深度体检；不补造结果。')}</div>
        </div>
      </section>`;
  }

  function drawCiChart() {
    const svg = $('#ci-chart');
    if (!svg) return;
    const weeks = state.activity?.weeks || [];
    const note = $('#ci-note');
    if (state.activity?.history_status === 'unavailable') {
      svg.innerHTML = `<text x="450" y="110" text-anchor="middle" class="chart-empty">GitHub CI 历史不可用</text>`;
      note.textContent = 'CI 历史读取失败；不显示为零。';
      return;
    }
    if (!weeks.length) {
      svg.innerHTML = `<text x="450" y="110" text-anchor="middle" class="chart-empty">还没有可用的 CI 样本</text>`;
      note.textContent = 'GitHub API 没有返回符合条件的 Windows 回归记录。';
      return;
    }
    const frame = chartFrame(svg, { width: 900, height: 220, left: 50, right: 18, top: 18, bottom: 34 });
    const series = weeks.map((week) => ({
      week: week.week,
      parallel: week.modes?.并行?.wait_median_seconds,
      serial: week.modes?.串行?.wait_median_seconds,
    }));
    const maxSeconds = Math.max(600, ...series.flatMap((row) => [row.parallel, row.serial].filter((value) => value != null)));
    const maxMinutes = Math.max(20, Math.ceil(maxSeconds / 300) * 5);
    let out = renderAxes(svg, frame, maxMinutes, 3, (value) => `${Math.round(value)}m`);
    const xAt = (index) => frame.left + (series.length === 1 ? frame.innerW / 2 : frame.innerW * index / (series.length - 1));
    const yAt = (value) => frame.top + frame.innerH - frame.innerH * ((value || 0) / 60) / maxMinutes;
    series.forEach((row, index) => {
      out += chartText(xAt(index), frame.height - 11, row.week.replace('2026-', ''), 'chart-x');
    });
    [['parallel', '并行等待', '#237a5b'], ['serial', '串行等待', '#a87418']].forEach(([key, label, color]) => {
      const points = series.map((row, index) => row[key] == null ? null : [xAt(index), yAt(row[key])]).filter(Boolean);
      if (!points.length) return;
      out += `<path d="${linePath(points)}" fill="none" stroke="${color}" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"/>`;
      points.forEach(([x, y]) => { out += `<circle cx="${x}" cy="${y}" r="3" fill="${color}" stroke="#fbfaf5" stroke-width="1.5"/>`; });
    });
    svg.innerHTML = out;
    note.textContent = `近 ${state.activity.window_weeks || 12} 周，每周最多 4 个成功样本；样本 ${num(state.activity.samples)} 个。等待时间含汇总、不含排队。`;
  }

  // ---- tab switching ----
  function showView(name, updateHash = true) {
    const valid = ['overview', 'architecture', 'health', 'weekly'];
    if (!valid.includes(name)) name = 'overview';
    $$('.view').forEach((view) => { view.hidden = view.id !== `view-${name}`; });
    $$('.tab').forEach((tab) => {
      const active = tab.dataset.view === name;
      tab.classList.toggle('is-active', active);
      tab.setAttribute('aria-selected', active ? 'true' : 'false');
    });
    if (updateHash && location.hash !== `#${name}`) history.replaceState(null, '', `#${name}`);
    if (name === 'architecture') renderArchitecture();
    if (name === 'health') renderHealth();
    if (name === 'weekly') renderWeekly();
    if (name === 'overview') drawSizeChart();
  }

  function bind() {
    $$('.tab').forEach((tab) => tab.addEventListener('click', () => showView(tab.dataset.view)));
    $$('.range-switch [data-range]').forEach((button) => button.addEventListener('click', () => {
      state.range = button.dataset.range === 'all' ? 'all' : Number(button.dataset.range);
      $$('.range-switch [data-range]').forEach((item) => item.classList.toggle('is-active', item === button));
      drawSizeChart();
    }));
    $$('[data-file-filter]').forEach((button) => button.addEventListener('click', () => {
      state.fileFilter = button.dataset.fileFilter;
      renderFiles();
    }));
    $('#module-search').addEventListener('input', (event) => { state.moduleSearch = event.target.value; renderModules(); });
    $('#file-search').addEventListener('input', (event) => { state.fileSearch = event.target.value; renderFiles(); });
    $('#finding-search').addEventListener('input', (event) => { state.findingSearch = event.target.value; renderFindings(); });
    $$('#finding-filters button').forEach((button) => button.addEventListener('click', () => {
      state.findingFilter = button.dataset.findingFilter;
      renderFindings();
    }));
    window.addEventListener('hashchange', () => showView(location.hash.slice(1), false));
    let resizeTimer;
    window.addEventListener('resize', () => {
      clearTimeout(resizeTimer);
      resizeTimer = setTimeout(() => {
        if (!$('#view-overview').hidden) drawSizeChart();
        if (!$('#view-weekly').hidden) drawCiChart();
      }, 160);
    });
  }

  async function init() {
    bind();
    const results = await Promise.allSettled([
      getJson('./records/repo.json'), getJson('./records/activity.json'), getJson('./records/health.json'),
    ]);
    if (results[0].status === 'fulfilled') state.repo = results[0].value;
    if (results[1].status === 'fulfilled') state.activity = results[1].value;
    if (results[2].status === 'fulfilled') state.health = results[2].value;
    if (!state.repo) {
      $('#global-notice').hidden = false;
      $('#global-notice').className = 'notice error';
      $('#global-notice').textContent = '仓库快照读取失败。没有真实数据时页面不会展示演示数字。';
      return;
    }
    renderHeader();
    notices();
    renderOverview();
    showView(location.hash.slice(1) || 'overview', false);
  }

  init();
})();
