/* developer diagnostics page with explicit maintenance handoff. */
(function () {
  const $ = id => document.getElementById(id);
  const node = veilElement;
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
    for (const id of ['diag-modules-summary', 'diag-config-summary', 'diag-issues-summary']) $(id).textContent = '';
    for (const id of ['diag-system', 'diag-modules', 'diag-recovery', 'diag-config', 'diag-issues']) $(id).replaceChildren();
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
  function stateClass(state) {
    if (state === 'running' || state === 'connected') return 'note-status done';
    if (state === 'error') return 'note-status expired';
    return ['attention', 'paused', 'connecting'].includes(state) ? 'note-status active' : 'note-status';
  }
  function makeRow(headItems, metas) {
    const box = node('div', 'context-row'), head = node('div', 'head');
    head.append(...headItems.filter(Boolean));
    box.append(head);
    for (const text of metas || []) if (text) box.append(node('div', 'meta', text));
    return box;
  }
  function pairRow(host, label, value) {
    const box = makeRow([node('strong', '', label), node('span', 'meta', value)]);
    host.append(box);
    return box;
  }

  function renderService(data) {
    const host = $('diag-system');
    if (!host) return;
    host.replaceChildren();
    const service = data.service || {}, memory = service.memory || {};
    const memoryText = memory.percent !== undefined
      ? memory.percent + '%（可用 ' + formatAttachmentSize(memory.free) + ' / 共 ' + formatAttachmentSize(memory.total) + '）'
      : (memory.load1 !== undefined ? 'load ' + memory.load1 : '未知');
    pairRow(host, '服务', (service.stopped ? '已停止' : service.ready ? '运行中' : '启动中')
      + (service.uptime_seconds ? ' · 已运行 ' + Math.floor(service.uptime_seconds / 60) + ' 分' : '')
      + (service.started_at ? ' · 上次启动 ' + shortTime(service.started_at) : ''));
    pairRow(host, '当前模型', (service.model || '未配置') + ' · 提交 ' + (service.commit || '未知')
      + '（' + (service.branch || '?') + '）');
    const hasCrash = Boolean(service.traceback || service.error_file);
    const fold = makeFold(hasCrash ? '系统环境与崩溃记录（有记录）' : '展开环境、数据大小与崩溃详情', hasCrash);
    const rows = [
      ['版本', (service.commit || '未知') + '（' + (service.branch || '?') + '）· 远端 ' + (service.remote_commit || '未知')],
      ['系统', (service.platform || '?') + ' · ' + (service.cpu_count || '?') + ' 核 · 内存 ' + memoryText],
      ['数据', (service.data_bytes_complete === false ? '至少 ' : '') + formatAttachmentSize(service.data_bytes) + ' · Python ' + (service.python || '?')],
      ['崩溃', service.error_file || '无记录'],
    ];
    if (service.traceback) rows.push(['崩溃栈帧', service.traceback]);
    for (const [label, value] of rows) pairRow(fold, label, value);
    host.append(fold);
  }

  function renderModules(data) {
    const host = $('diag-modules');
    if (!host) return;
    const modules = data.modules || [];
    $('diag-modules-summary').textContent = ' · ' + modules.length + ' 个';
    host.replaceChildren(...modules.map(module => makeRow([
      node('strong', '', module.name),
      node('span', stateClass(module.state), module.state_label),
      module.last_ok_at ? node('time', '', '正常 ' + shortTime(module.last_ok_at)) : null,
      module.last_fail_at ? node('time', '', '失败 ' + shortTime(module.last_fail_at)) : null,
    ], [module.reason, module.evidence,
      module.upstream_issues?.length ? '上游影响：' + module.upstream_issues.join('、')
        : module.depends_on_labels?.length ? '依赖：' + module.depends_on_labels.join('、') : '',
    ])));
  }

  function openMemoryReview() {
    const panel = $('diag-memory-review'), host = $('diag-memory-review-list');
    if (!panel.open) { document.body.append(panel); panel.showModal(); $('diag-memory-review-title').focus(); }
    host.replaceChildren();
    host.append(node('p', 'muted', '正在读取草稿…'));
    const reasons = {
      'legacy record has no source window': '没有可定位的原聊天，不能安全补写。',
      'missing source window or title': '缺原聊天或标题，不能安全补写。',
      'missing source version': '缺少当时的记忆版本，不能覆盖现在的记忆。',
      'target changed since the draft': '原记忆后来已修改，请打开现有记忆对照。',
      'draft still fails quality review': '这份草稿没通过检查，未写进记忆。',
      'draft fails safety or length review': '草稿未通过安全或长度检查。',
    };
    fetchJson('/api/diagnostics/memory-review').then(data => {
      host.replaceChildren();
      const items = data.items || [];
      if (!items.length) host.append(node('p', 'muted', '没有待核查的记忆草稿。'));
      for (const item of items) {
        const buttons = node('div', 'inline-controls');
        const box = makeRow([
          node('strong', '', item.title || (item.memory_id ? '现有记忆的更新草稿' : '未写入的新记忆草稿')),
          item.time ? node('time', '', shortTime(item.time)) : null,
        ], [
          reasons[item.reason] || (item.status === 'needs-source'
            ? '没有可定位的原聊天，不能安全补写。' : '未通过自动整理，原记忆没有被覆盖。'),
          item.message_count ? '保留 ' + item.message_count + ' 条来源记录的引用。' : '',
        ]);
        if (item.draft) {
          const draft = node('details');
          draft.append(node('summary', '', '查看草稿'), node('pre', 'reader-why', item.draft));
          box.append(draft);
          const copyDraft = node('button', 'veil-btn sm', '复制草稿');
          copyDraft.onclick = () => copy(item.draft, '草稿已复制，原记忆没有改动。');
          buttons.append(copyDraft);
        }
        if (item.memory_id && window.veilWorkspace?.openMemory) {
          const target = node('button', 'veil-btn sm', '打开现有记忆');
          target.onclick = () => { panel.close(); window.veilWorkspace.openMemory(item.memory_id); };
          buttons.append(target);
        }
        const dismiss = node('button', 'veil-btn sm', '不采用这条草稿');
        dismiss.onclick = async () => {
          if (!window.confirm('将这条草稿移出待核查；不会删除或修改正式记忆。')) return;
          dismiss.disabled = true;
          try {
            await fetchJson('/api/diagnostics/memory-review',
              { source_key: item.source_key, ref: item.ref, action: 'dismiss' }, '关闭草稿失败');
            openMemoryReview();
            if (document.body.dataset.currentPage === 'diagnostics') load();
          } catch (error) { notify(error.message, 'error'); dismiss.disabled = false; }
        };
        buttons.append(dismiss);
        box.append(buttons);
        host.append(box);
      }
    }).catch(error => {
      host.replaceChildren();
      host.append(node('p', 'muted', error.message || '读取失败，请重试。'));
      const retry = node('button', 'veil-btn sm', '重新读取');
      retry.onclick = openMemoryReview;
      host.append(retry);
    });
  }
  window.openMemoryReview = openMemoryReview;

  function renderRecovery(data) {
    const host = $('diag-recovery');
    if (!host) return;
    host.replaceChildren();
    const {auto_recovered: recovered = [], manual_actions: actions = []} = data.recovery || {};
    const handoffs = data.maintenance || [], unknownActions = data.unverified_actions || [];
    const review = handoffs.find(item => item.source === 'experience_review');
    const manualItems = actions.filter(item => !(review && item.module === '记忆后台整理' && item.page === 'brain-health'));
    if (review) {
      const button = node('button', 'veil-btn sm', '查看待核查草稿');
      button.onclick = openMemoryReview;
      host.append(makeRow([node('strong', '', '记忆草稿'), button], [review.text]));
    }
    for (const item of unknownActions) {
      const box = makeRow([node('span', 'note-status active', '结果未确认'),
        node('strong', 'note-text', item.tool), node('time', '', shortTime(item.time))],
      [item.target || '原工具回执']);
      if (!window.veilMobile) {
        const verify = makeFold('核实这一项', false);
        const evidence = node('input', 'veil-input');
        evidence.placeholder = '核实依据，如目标的最新回执';
        evidence.setAttribute('aria-label', '核实依据');
        evidence.maxLength = 400;
        verify.append(evidence);
        for (const [label, outcome] of [['确认已执行', 'executed'], ['确认未执行', 'not_executed']]) {
          const button = node('button', 'veil-btn sm', label);
          button.type = 'button';
          button.onclick = async () => {
            if (!evidence.value.trim()) { evidence.focus(); return; }
            button.disabled = true;
            try {
              await fetchJson('/api/diagnostics/verify-tool',
                { request_id: item.request_id, call_id: item.call_id, outcome, evidence: evidence.value },
                '保存核实结果失败');
              load();
            } catch (error) { notify(error.message, 'error'); button.disabled = false; }
          };
          verify.append(button);
        }
        box.append(verify);
      }
      host.append(box);
    }
    for (const item of manualItems) {
      const head = [node('strong', '', item.title || item.module || ''),
        item.time ? node('time', '', shortTime(item.time)) : null];
      if (item.page) {
        const review = item.module === '记忆后台整理' && item.page === 'brain-health';
        const button = node('button', 'veil-btn sm', review ? '查看待核查草稿' : '打开相关页面');
        button.type = 'button';
        button.onclick = review ? openMemoryReview : () => window.veilWorkspace.go(item.page);
        head.push(button);
      }
      host.append(makeRow(head, [item.detail]));
    }
    const notices = handoffs.filter(item => item.source !== 'experience_review');
    const showNotices = notices.filter(item => !window.veilMobile || item.source !== 'unverified_actions' || !unknownActions.length);
    if (!host.childElementCount && !showNotices.some(item => !item.handled_at)) {
      host.append(node('p', 'muted', '目前没有待处理项。'));
    }
    if (showNotices.length) {
      const fold = makeFold('维护提醒（' + showNotices.length + '）', !host.childElementCount);
      for (const item of showNotices) {
        const text = window.veilMobile && item.source === 'unverified_actions'
          ? '尚有工具操作结果未确认。原操作不会自动重发。' : item.text;
        const row = makeRow([node('strong', '', text)]);
        if (!window.veilMobile && !item.handled_at) {
          const take = node('button', 'veil-btn sm', '停止这条提醒');
          take.type = 'button';
          take.onclick = async () => {
            take.disabled = true;
            try { await fetchJson('/api/diagnostics/handoff', { id: item.id }, '停止提醒失败'); load(); }
            catch (error) { notify(error.message, 'error'); take.disabled = false; }
          };
          row.append(take);
        } else if (item.handled_at) {
          row.append(node('div', 'meta', '已停止提醒，问题尚未解决。'));
        }
        fold.append(row);
      }
      host.append(fold);
    }
    if (recovered.length) {
      const fold = makeFold('已自动恢复（' + recovered.length + '）', false);
      for (const item of recovered) fold.append(makeRow([node('strong', '', item.title || item.module),
        item.time ? node('time', '', shortTime(item.time)) : null], [item.detail]));
      host.append(fold);
    }
  }

  function renderConfig(data) {
    const host = $('diag-config');
    if (!host) return;
    host.replaceChildren();
    const items = data.config || [];
    const summary = $('diag-config-summary');
    if (summary) summary.textContent = items.length ? items.length + ' 条需关注' : (data.generated_at ? '未发现问题' : '还没算过');
    if (!items.length) {
      host.append(node('p', 'muted', '没有发现配置问题（工具预算需发生过一次真实请求后计算）。'));
      return;
    }
    for (const item of items) {
      const chip = item.level === 'error' ? 'expired' : item.level === 'warning' ? 'active' : '';
        host.append(makeRow([
        node('span', 'note-status ' + chip, item.level === 'unknown' ? '尚无数据' :
          item.level === 'error' ? '异常' : '提醒'),
        node('strong', '', item.title || ''),
      ], [item.detail, item.evidence, item.hint]));
    }
  }

  function issueBadges(issue) {
    const parts = [];
    if (issue.confirmed === false) parts.push('可能关联，未经确认');
    if (issue.recovery === 'confirmed') parts.push('已恢复');
    else if (issue.confirmed !== false) parts.push('恢复未知');
    if (issue.denial) parts.push(issue.denial.label + (issue.denial.confidence === 'exact' ? '' : '（按文案判断）'));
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
    const fold = makeFold(detail.length > 140 ? detail.slice(0, 120) + '…（展开）' : '详情与操作', false);
    if (detail) fold.append(node('div', 'meta', detail.slice(0, 1200)));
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
    box.replaceChildren();
    box.append(node('h3', '', '这一轮发生了什么'));
    if (chain.confirmed === false) {
      box.append(node('p', 'note-status active', '可能关联，未经确认'));
    }
    const reply = node('div', 'muted', chain.request_id ? 'request ' + chain.request_id : '');
    if (chain.request_ids && chain.request_ids.length > 1) reply.textContent += '（这次唤醒共 ' + chain.request_ids.length + ' 个请求）';
    if (chain.run_id) reply.textContent += (reply.textContent ? ' · ' : '') + 'run ' + chain.run_id;
    box.append(reply);
    const steps = [];
    if (chain.messages && chain.messages.length) {
      steps.push('你这条消息：' + chain.messages.filter(m => m.user === true).length + ' 条（只显示字数，正文不进诊断页）');
    } else if (chain.note) steps.push(chain.note);
    else if (chain.run_id) steps.push('这次唤醒没有单独的聊天消息（只记了它自己发起的请求）。');
    if (chain.autonomy) steps.push('自主活动：' + (chain.autonomy.result || '?') + ' · ' + (chain.autonomy.result_reason || '').slice(0, 160));
    if (chain.recall) {
      const recall = chain.recall;
      steps.push('召回：记忆库 ' + (recall.ombre || []).length + ' 条 · 不可见 ' + (recall.hidden || []).length
        + ' · 判官选 ' + ((recall.judge || {}).picked || []).length + ' · 注入 ' + (recall.injected || []).length
        + ((recall.budget_dropped || []).length ? ' · 预算裁掉 ' + recall.budget_dropped.length : '')
        + (recall.failure ? ' · 失败于 ' + recall.failure : ''));
    }
    (chain.model_calls || []).forEach((call, index) => steps.push('模型请求 ' + (call.step || index + 1) + '：'
      + (call.sent === false ? '未发送（预检）' : (call.usage_status || '已发送'))
      + (call.latency_seconds ? ' · ' + call.latency_seconds + ' 秒' : '')
      + (call.finish_reason ? ' · ' + call.finish_reason : '')));
    (chain.tools || []).forEach(tool => steps.push('工具 ' + (tool.tool || '?') + '：' + (tool.state || '?')
      + (tool.call_id ? ' · ' + tool.call_id : '')));
    const list = node('div', 'context-list');
    steps.forEach(text => list.append(node('div', 'meta', text)));
    box.append(list);
    const actions = node('div', 'diag-actions');
    if (chain.request_id) {
      const snapshot = node('button', 'veil-btn sm', '打开这一轮的请求快照');
      snapshot.type = 'button';
      snapshot.onclick = () => window.veilWorkspace.go('instructions', 'request:' + chain.request_id);
      actions.append(snapshot);
    }
    const close = node('button', 'veil-btn sm', '收起');
    close.type = 'button';
    close.onclick = () => { box.replaceChildren(); trigger.focus(); };
    actions.append(close);
    box.append(actions);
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
      renderModules(data);
      renderConfig(data);
      const customFilter = ($('diag-hours')?.value && $('diag-hours').value !== '72') || $('diag-module')?.value;
      if (customFilter) queryIssues();
      else renderIssues(data);
      renderService(data);
      if (state) state.textContent = '更新于 ' + shortTime(data.generated_at);
    }).catch(error => {
      renderFailure(error && error.message ? error.message : '连接问题');
      notify('诊断读取失败；聊天和其他页面不受影响。', 'error');
    }).then(() => { loading = false; });
  }

  async function copyReport(issueId, defaultHours) {
    const button = issueId ? null : $('diag-copy');
    if (button) button.disabled = true;
    const hours = $('diag-hours')?.value || defaultHours || '72';
    const scope = issueId ? 'issue&id=' + encodeURIComponent(issueId) : 'overview';
    try {
      const body = await fetchJson('/api/diagnostics/report?scope=' + scope + '&hours=' + encodeURIComponent(hours));
      if (!body.text) throw new Error('empty');
      copy(body.text, issueId ? '这条异常已复制。' : '诊断报告已复制（不含聊天和记忆正文）。');
    } catch {
      notify(issueId ? '这条暂时复制不了。' : '报告暂时生成不了。', 'error');
    } finally {
      if (button) button.disabled = false;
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
  if ($('diag-copy')) $('diag-copy').onclick = () => copyReport();
  const commands = $('diag-commands');
  if (commands && !window.veilMobile) {
    commands.hidden = false;
    commands.ontoggle = async () => {
      if (!commands.open) return;
      const host = $('diag-links');
      try {
        const data = await fetchJson('/api/diagnostics/links');
        host.replaceChildren(...data.items.filter(item => item.state === 'command')
          .map(item => makeRow([node('strong', '', item.name)], [item.hint])));
      } catch (error) {
        host.replaceChildren(node('p', 'muted', error.message));
      }
    };
  }
})();
