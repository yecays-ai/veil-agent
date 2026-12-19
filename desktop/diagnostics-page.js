/* developer diagnostics page with explicit maintenance handoff. */
(function () {
  const $ = id => document.getElementById(id);
  const node = veilElement;
  const button = (label, action) => {
    const el = node('button', 'veil-btn sm', label);
    el.type = 'button';
    el.onclick = action;
    return el;
  };
  let loading = false;

  function makeFold(summaryText, open) {
    const d = node('details', 'diag-fold');
    if (open) d.open = true;
    d.append(node('summary', '', summaryText));
    return d;
  }
  async function fetchJson(path, body, fallback) {
    const response = await api(path, body);
    if (response?.ok) return body ? undefined : response.json();
    const error = await response?.json().catch(() => null);
    throw new Error(error?.error || fallback || 'HTTP ' + (response?.status || 0));
  }
  function renderFailure(message) {
    $('diag-state').textContent = '读取失败';
    $('diag-issues-summary').textContent = '';
    $('diag-recovery').replaceChildren();
    $('diag-issues').replaceChildren();
    $('diag-recovery').append(node('p', 'note-status expired', '诊断暂时读不到：' + message));
  }
  function shortTime(value) {
    if (!value) return '';
    const date = new Date(value);
    if (isNaN(date.getTime())) return String(value);
    const clock = String(date.getHours()).padStart(2, '0') + ':' + String(date.getMinutes()).padStart(2, '0');
    return date.toDateString() === new Date().toDateString() ? clock
      : (date.getMonth() + 1) + '月' + date.getDate() + '日 ' + clock;
  }
  function copy(text, done) {
    const work = window.veilDesktop && window.veilDesktop.copyText
      ? window.veilDesktop.copyText(text) : navigator.clipboard.writeText(text);
    Promise.resolve(work).then(() => notify(done || '已复制。'), () => notify('复制失败，请重试。', 'error'));
  }
  function makeRow(headItems, metas) {
    const box = node('div', 'context-row'), head = node('div', 'head');
    head.append(...headItems.filter(Boolean));
    box.append(head);
    for (const text of metas || []) if (text) box.append(node('div', 'meta', text));
    return box;
  }
  async function openMemoryReview() {
    const panel = $('diag-memory-review'), host = $('diag-memory-review-list');
    if (!panel.open) { document.body.append(panel); panel.showModal(); $('diag-memory-review-title').focus(); }
    host.replaceChildren(node('p', 'muted', '正在读取草稿…'));
    try {
      const {items} = await fetchJson('/api/diagnostics/memory-review');
      host.replaceChildren();
      if (!items.length) host.append(node('p', 'muted', '没有待核查的记忆草稿。'));
      for (const item of items) {
        const row = makeRow([node('strong', '', item.title || '未写入的草稿'),
          node('time', '', shortTime(item.time))], [item.reason,
          item.message_count ? '保留 ' + item.message_count + ' 条原文引用。' : '']);
        if (item.draft) {
          const draft = makeFold('查看草稿', false);
          draft.append(node('pre', 'reader-why', item.draft),
            button('复制草稿', () => copy(item.draft)));
          row.append(draft);
        }
        if (item.memory_id) row.append(button('打开现有记忆', () => {
          panel.close(); window.veilWorkspace.openMemory(item.memory_id);
        }));
        row.append(button('不采用', async event => {
          if (!window.confirm('移出这条草稿？正式记忆不变。')) return;
          await saveAction(event.currentTarget, '/api/diagnostics/memory-review', {
            source_key: item.source_key, ref: item.ref, action: 'dismiss',
          }, '关闭草稿失败', () => { openMemoryReview(); load(); });
        }));
        host.append(row);
      }
    } catch (error) {
      host.replaceChildren(node('p', 'muted', error.message), button('重新读取', openMemoryReview));
    }
  }

  async function saveAction(control, path, data, fallback, refresh = load) {
    control.disabled = true;
    try { await fetchJson(path, data, fallback); refresh(); }
    catch (error) { notify(error.message, 'error'); }
    finally { control.disabled = false; }
  }
  window.openMemoryReview = openMemoryReview;

  function renderRecovery(data) {
    const host = $('diag-recovery');
    const {auto_recovered: recovered = [], manual_actions: actions = []} = data.recovery || {};
    const notices = data.maintenance || [], unknown = data.unverified_actions || [];
    const review = notices.find(item => item.source === 'experience_review');
    host.replaceChildren();
    if (review) host.append(makeRow([node('strong', '', '记忆草稿'),
      button('查看待核查草稿', openMemoryReview)], [review.text]));
    for (const item of unknown) {
      const row = makeRow([node('span', 'note-status active', '结果未确认'),
        node('strong', 'note-text', item.tool), node('time', '', shortTime(item.time))],
      [item.target || '原工具回执']);
      if (!window.veilMobile) {
        const verify = makeFold('核实这一项', false);
        const evidence = node('input', 'veil-input');
        evidence.placeholder = '核实依据';
        evidence.setAttribute('aria-label', '核实依据');
        evidence.maxLength = 400;
        verify.append(evidence);
        for (const [label, outcome] of [['确认已执行', 'executed'], ['确认未执行', 'not_executed']]) {
          verify.append(button(label, event => {
            if (!evidence.value.trim()) { evidence.focus(); return; }
            return saveAction(event.currentTarget, '/api/diagnostics/verify-tool',
              {request_id: item.request_id, call_id: item.call_id, outcome, evidence: evidence.value}, '保存核实失败');
          }));
        }
        row.append(verify);
      }
      host.append(row);
    }
    for (const item of actions) {
      const draft = item.module === '记忆后台整理' && item.page === 'brain-health';
      if (draft && review) continue;
      host.append(makeRow([node('strong', '', item.title),
        draft ? button('查看待核查草稿', openMemoryReview)
          : item.page && button('打开相关页面', () => window.veilWorkspace.go(item.page))],
      [item.detail]));
    }
    for (const item of data.config || []) if (item.level === 'warning') {
      host.append(makeRow([node('strong', '', item.title)], [item.detail]));
    }
    const other = notices.filter(item => item.source !== 'experience_review'
      && !(window.veilMobile && item.source === 'unverified_actions' && unknown.length));
    if (!host.childElementCount && !other.some(item => !item.handled_at)) {
      host.append(node('p', 'muted', '目前没有待处理项。'));
    }
    if (other.length) {
      const fold = makeFold('维护提醒（' + other.length + '）', !host.childElementCount);
      for (const item of other) {
        fold.append(makeRow([node('strong', '', window.veilMobile && item.source === 'unverified_actions'
          ? '工具结果仍未确认，原操作不会自动重发。' : item.text),
        !window.veilMobile && !item.handled_at && button('停止这条提醒', event =>
          saveAction(event.currentTarget, '/api/diagnostics/handoff', {id: item.id}, '停止提醒失败'))],
        [item.handled_at && '已停止提醒，问题尚未解决。']));
      }
      host.append(fold);
    }
    if (recovered.length) {
      const fold = makeFold('已自动恢复（' + recovered.length + '）', false);
      for (const item of recovered) fold.append(makeRow([node('strong', '', item.title)], [item.detail]));
      host.append(fold);
    }
  }

  function issueBadges(issue) {
    const parts = [];
    if (issue.confirmed === false) parts.push('可能关联，未经确认');
    if (issue.recovery === 'confirmed') parts.push('已恢复');
    else if (issue.kind !== 'denial' && issue.confirmed !== false) parts.push('恢复未知');
    return parts.join(' · ');
  }

  function buildIssueRow(issue, data) {
    const when = shortTime(issue.time) || (issue.observed_at
      ? '时间未知 · 本次运行内 ' + shortTime(issue.observed_at) + ' 看到' : '时间未知');
    const box = makeRow([
      node('time', '', when),
      node('span', 'note-status ' + (issue.severity === 'error' ? 'expired' : issue.severity === 'attention' ? 'active' : ''),
        issue.module_label || ''),
      node('strong', 'note-text', issue.title || ''),
    ], [issueBadges(issue)]);
    const detail = String(issue.detail || '');
    const fold = makeFold('详情与操作', false);
    if (detail) box.append(node('div', 'meta', detail.length > 140 ? detail.slice(0, 140) + '…' : detail));
    if (detail.length > 140) fold.append(node('div', 'meta', detail));
    const copyButton = node('button', 'veil-btn sm', '复制这条异常');
    copyButton.type = 'button';
    copyButton.onclick = () => copyReport(issue.id, data.hours);
    fold.append(copyButton);
    if (issue.request_id || issue.run_id || issue.call_id) {
      const traceButton = node('button', 'veil-btn sm', '查看这一轮');
      traceButton.type = 'button';
      const trace = node('div', 'context-list');
      traceButton.onclick = () => loadTrace(issue, trace, traceButton);
      fold.append(traceButton, trace);
    }
    box.append(fold);
    return box;
  }

  function renderIssues(data, totalOverride) {
    const host = $('diag-issues');
    if (!host) return;
    host.replaceChildren();
    const activeHours = $('diag-hours')?.value || data.hours || 72;
    const items = (data.issues || []).filter(item => item.severity !== 'info' || item.kind === 'denial').slice(0, 60);
    const summary = $('diag-issues-summary');
    const countVal = totalOverride ?? data.counts?.issues ?? items.length;
    if (summary) summary.textContent = countVal + ' 条记录';
    if (!items.length) return void host.append(node('p', 'muted', '最近 ' + activeHours + ' 小时没有匹配的异常。'));
    items.slice(0, 8).forEach(issue => host.append(buildIssueRow(issue, data)));
    if (items.length > 8) {
      const fold = makeFold('展开其余 ' + (items.length - 8) + ' 条异常日志', false);
      items.slice(8).forEach(issue => fold.append(buildIssueRow(issue, data)));
      host.append(fold);
    }
  }

  function traceLine(chain, box, trigger) {
    const {request_id: request, run_id: run, autonomy, tools = [], model_calls: calls = [], recall} = chain;
    box.replaceChildren(node('h3', '', '这一轮发生了什么'));
    if (chain.note || !chain.confirmed) box.append(node('p', 'muted', chain.note || '关联未经确认。'));
    for (const [label, text] of [
      ['请求', request], ['唤醒', run], ['自主活动', autonomy && [autonomy.result, autonomy.result_reason].join(' · ')],
      ...calls.map((call, index) => ['模型请求 ' + (call.step || index + 1), [
        call.sent === false ? '未发送' : call.usage_status || '已发送',
        call.latency_seconds != null && call.latency_seconds + ' 秒', call.finish_reason,
      ].filter(Boolean).join(' · ')]),
      ['记忆', recall && ['注入 ' + (recall.injected?.length || 0) + ' 条',
        recall.budget_dropped?.length && ('预算裁掉 ' + recall.budget_dropped.length + ' 条'),
        recall.failure].filter(Boolean).join(' · ')],
      ...tools.map(tool => [tool.tool, [tool.state, tool.call_id].filter(Boolean).join(' · ')]),
    ]) if (text) box.append(node('div', 'meta', label + '：' + text));
    if (request) box.append(button('请求快照', () => window.veilWorkspace.go('instructions', 'request:' + request)));
    box.append(button('收起', () => { box.replaceChildren(); trigger.focus(); }));
  }

  async function loadTrace(issue, box, trigger) {
    const params = new URLSearchParams(issue.request_id ? {request_id: issue.request_id}
      : issue.run_id ? {run_id: issue.run_id} : {call_id: issue.call_id});
    trigger.disabled = true;
    box.replaceChildren(node('p', 'muted', '正在读取…'));
    try {
      const {chain} = await fetchJson('/api/diagnostics/trace?' + params);
      if (chain) traceLine(chain, box, trigger);
      else box.replaceChildren(node('p', 'muted', '查不到这一轮。'));
    } catch (error) {
      box.replaceChildren(node('p', 'muted', '暂时读不到这一轮：' + error.message));
    } finally {
      trigger.disabled = false;
    }
  }

  function ensureFilters() {
    const host = $('diag-filters');
    if (!host || host.dataset.ready === '1') return;
    host.dataset.ready = '1';
    const makeSelect = (id, label, options, defaultValue) => {
      const wrap = node('label', 'muted', label + ' ');
      const select = document.createElement('select');
      select.id = id;
      select.setAttribute('aria-label', label);
      for (const [value, text] of options) {
        const option = node('option', '', text);
        option.value = value;
        if (value === defaultValue) option.selected = true;
        select.append(option);
      }
      select.onchange = queryIssues;
      wrap.append(select);
      host.append(wrap);
    };
    makeSelect('diag-hours', '时间范围', [
      ['24', '最近 24 小时'], ['72', '最近 72 小时'], ['168', '最近 7 天'], ['720', '最近 30 天'],
    ], '72');
    makeSelect('diag-module', '模块筛选', [
      ['', '全部模块'], ['model', '模型接口'], ['tools', '工具执行'], ['mcp', 'MCP 服务'],
      ['autonomy', '自主活动'], ['memory', '记忆'], ['memory_tidy', '记忆后台整理'],
      ['consolidation', '认知巩固'], ['brain_health', 'Brain 健康巡检'],
      ['runtime', '运行安全摘要'], ['chat', '聊天服务'],
    ], '');
  }

  function queryIssues() {
    const hours = $('diag-hours')?.value || '72';
    const mod = $('diag-module')?.value || '';
    const summary = $('diag-issues-summary');
    if (summary) summary.textContent = '查询中…';
    fetchJson('/api/diagnostics/issues?hours=' + encodeURIComponent(hours) + '&limit=120'
      + (mod ? '&module=' + encodeURIComponent(mod) : ''))
      .then(body => renderIssues({ issues: body.items || [], hours: Number(hours) }, body.total))
      .catch(error => notify('异常日志查询失败（' + (error && error.message ? error.message : '连接问题') + '）。', 'error'));
  }

  function load() {
    if (loading) return;
    loading = true;
    ensureFilters();
    const state = $('diag-state');
    if (state) state.textContent = '读取中…';
    fetchJson('/api/diagnostics/overview').then(data => {
      if (!data?.generated_at) throw new Error('没有收到诊断数据');
      renderRecovery(data);
      const service = data.service || {};
      const serviceState = service.stopped ? '服务已停止' : service.ready ? '服务运行中' : '服务启动中';
      $('diag-version').textContent = [serviceState, service.commit, service.model].filter(Boolean).join(' · ');
      const customFilter = ($('diag-hours')?.value && $('diag-hours').value !== '72') || $('diag-module')?.value;
      if (customFilter) queryIssues();
      else renderIssues(data);
      if (state) state.textContent = '更新于 ' + shortTime(data.generated_at);
    }).catch(error => {
      renderFailure(error && error.message ? error.message : '连接问题');
      notify('诊断读取失败；聊天和其他页面不受影响。', 'error');
    }).then(() => { loading = false; });
  }

  function showReport() {
    openWorkspaceModal('诊断报告', '不含聊天或记忆正文', async body => {
      try {
        const hours = $('diag-hours')?.value || '72';
        const {text} = await fetchJson('/api/diagnostics/report?scope=overview&hours=' + encodeURIComponent(hours));
        body.append(button('复制', () => copy(text)), node('pre', 'report-preview-box', text));
      } catch (error) {
        body.append(node('p', 'muted', error.message));
      }
    });
  }

  async function copyReport(issueId, defaultHours) {
    try {
      const {text} = await fetchJson('/api/diagnostics/report?scope=issue&id='
        + encodeURIComponent(issueId) + '&hours=' + encodeURIComponent(defaultHours));
      copy(text, '这条异常已复制。');
    } catch (error) {
      notify(error.message, 'error');
    }
  }

  window.diagnosticsRenderStatus = function (status) {
    const runtime = status.runtime_status || {};
    $('runtime-status').textContent = runtime.message || $('service-status').textContent;
    $('runtime-details').hidden = !runtime.state || runtime.state === 'healthy';
    $('runtime-detail-text').textContent = $('runtime-details').hidden ? '' :
      [runtime.time, runtime.module + ' · ' + runtime.classification + ' · ' + runtime.code, runtime.action]
        .filter(Boolean).join('\n');
    const attention = $('diagnostics-attention');
    const count = Number.isInteger(status.maintenance_attention) ? status.maintenance_attention : 0;
    attention.hidden = count <= 0;
    const label = count > 0 ? '诊断，' + count + ' 项待处理' : '诊断';
    attention.parentElement.setAttribute('aria-label', label);
    attention.parentElement.title = label;
  };
  window.diagnosticsLoad = load;
  if (document.body.dataset.currentPage === 'diagnostics') load();
  if ($('diag-refresh')) $('diag-refresh').onclick = load;
  if ($('diag-copy')) $('diag-copy').onclick = showReport;
})();
