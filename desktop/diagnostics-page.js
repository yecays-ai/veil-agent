/* developer diagnostics page with explicit maintenance handoff. */
(function () {
  const $ = id => document.getElementById(id);
  const node = veilElement;
  const FAILURE_HOSTS = ['diag-system', 'diag-modules', 'diag-recovery', 'diag-config', 'diag-issues', 'diag-links'];
  const FAILURE_SUMMARIES = ['diag-modules-summary', 'diag-recovery-summary', 'diag-config-summary', 'diag-issues-summary'];
  let links = [], loading = false;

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
    links = [];
    for (const id of FAILURE_HOSTS) {
      const host = $(id);
      host?.replaceChildren(node('p', 'note-status expired', '诊断读取失败：' + message));
    }
    for (const id of FAILURE_SUMMARIES) {
      const summary = $(id);
      if (summary) summary.textContent = '读取失败';
    }
    for (const id of ['diag-version', 'diag-state']) {
      const item = $(id);
      if (item) item.textContent = id === 'diag-state' ? '诊断读取失败' : '';
    }
    const detail = $('diag-detail');
    if (detail) { detail.hidden = true; detail.replaceChildren(); }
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
    const version = $('diag-version');
    if (version) version.textContent = shortTime(data.generated_at);
  }

  function buildModuleRow(module, inlineEvidence) {
    const box = makeRow([
      node('strong', '', module.name),
      node('span', stateClass(module.state), module.state_label),
      module.last_ok_at ? node('time', '', '正常 ' + shortTime(module.last_ok_at)) : null,
      module.last_fail_at ? node('time', '', '失败 ' + shortTime(module.last_fail_at)) : null,
    ], [
      module.reason,
      Array.isArray(module.upstream_issues) && module.upstream_issues.length
        ? '上游影响：' + module.upstream_issues.join('、')
        : (Array.isArray(module.depends_on_labels) && module.depends_on_labels.length
          ? '依赖：' + module.depends_on_labels.join('、') : ''),
    ]);
    if (module.evidence) {
      if (inlineEvidence) box.append(node('div', 'meta', '依据：' + module.evidence));
      else {
        const fold = makeFold('查看状态依据', false);
        fold.append(node('div', 'meta', module.evidence));
        box.append(fold);
      }
    }
    return box;
  }

  function renderModules(data) {
    const host = $('diag-modules');
    if (!host) return;
    host.replaceChildren();
    const modules = Array.isArray(data.modules) ? data.modules : [];
    const attention = modules.filter(m => ['attention', 'error'].includes(m.state));
    const summary = $('diag-modules-summary');
    if (summary) summary.textContent = attention.length
      ? attention.length + ' 个需要注意' : '全部正常或空闲（共 ' + modules.length + ' 个）';
    const priority = modules.filter(module => ['error', 'attention', 'paused', 'connecting'].includes(module.state)
      || (module.upstream_issues && module.upstream_issues.length));
    const calm = modules.filter(module => !priority.includes(module));
    priority.forEach(module => host.append(buildModuleRow(module, true)));
    if (!calm.length) return;
    if (!priority.length) { calm.forEach(module => host.append(buildModuleRow(module, false))); return; }
    const fold = makeFold('其余 ' + calm.length + ' 个正常 / 空闲模块', false);
    calm.forEach(module => fold.append(buildModuleRow(module, false)));
    host.append(fold);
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
    const rec = data.recovery || {};
    const autoItems = Array.isArray(rec.auto_recovered) ? rec.auto_recovered : [];
    const manualItems = Array.isArray(rec.manual_actions) ? rec.manual_actions : [];
    const summary = $('diag-recovery-summary');
    if (summary) summary.textContent = '待人工 ' + manualItems.length + ' 项 · 自动恢复 ' + autoItems.length + ' 项';
    const handoffs = Array.isArray(data.maintenance) ? data.maintenance : [];
    const unknownActions = Array.isArray(data.unverified_actions) ? data.unverified_actions : [];
    const canVerify = !window.veilMobile; // The phone gateway exposes these receipts read-only.
    for (const item of handoffs) {
      const head = [node('span', 'note-status active', item.handled_at ? '已接管 · 待解决' : '待接管'),
        node('strong', '', item.text)];
      if (item.source === 'experience_review') {
        const review = node('button', 'veil-btn sm primary', '查看待核查条目');
        review.onclick = openMemoryReview;
        head.push(review);
      }
      if (canVerify && !item.handled_at && item.source !== 'experience_review') {
        const take = node('button', 'veil-btn sm primary', '接管');
        take.type = 'button';
        take.onclick = async () => {
          take.disabled = true;
          try { await fetchJson('/api/diagnostics/handoff', { id: item.id }, '接管失败'); await load(); }
          catch (error) { notify(error.message, 'error'); take.disabled = false; }
        };
        head.push(take);
      }
      host.append(makeRow(head));
    }
    for (const item of unknownActions) {
      if (!canVerify) {
        host.append(makeRow([node('span', 'note-status active', '结果未确认'),
          node('strong', 'note-text', item.tool), node('time', '', shortTime(item.time))],
        [item.target || '原工具回执']));
        continue;
      }
      const evidence = node('input', 'veil-input');
      evidence.placeholder = '核实依据，如目标的最新回执';
      evidence.setAttribute('aria-label', '核实依据');
      evidence.maxLength = 400;
      const box = makeRow([node('strong', '', item.tool + ' · ' + (item.target || '原工具回执')),
        node('time', '', shortTime(item.time))]);
      box.append(evidence);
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
            await load();
          } catch (error) { notify(error.message, 'error'); button.disabled = false; }
        };
        box.append(button);
      }
      host.append(box);
    }
    if (!autoItems.length && !manualItems.length && !handoffs.length && !unknownActions.length) {
      host.append(node('p', 'muted', '当前没有自动恢复记录或需要人工处理的问题。'));
      return;
    }
    for (const item of manualItems) {
      const head = [node('span', 'note-status ' + (item.severity === 'error' ? 'expired' : 'active'), '待人工'),
        node('strong', '', (item.module ? item.module + ' · ' : '') + (item.title || '')),
        item.time ? node('time', '', shortTime(item.time)) : null];
      if (item.page) {
        const button = node('button', 'veil-btn sm primary', '去处理');
        button.type = 'button';
        button.onclick = (item.page === 'brain-health' && String(item.title).includes('经历整理有'))
          ? openMemoryReview : () => window.veilWorkspace.go(item.page);
        head.push(button);
      }
      host.append(makeRow(head, [item.detail]));
    }
    const autoRow = item => makeRow([
      node('span', 'note-status done', '自动恢复'),
      node('strong', '', (item.module ? item.module + ' · ' : '') + (item.title || '')),
      item.time ? node('time', '', shortTime(item.time)) : null,
    ], [item.detail]);
    autoItems.slice(0, 3).forEach(item => host.append(autoRow(item)));
    if (autoItems.length > 3) {
      const fold = makeFold('展开其余 ' + (autoItems.length - 3) + ' 条自动恢复记录', false);
      autoItems.slice(3).forEach(item => fold.append(autoRow(item)));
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
      const copyButton = node('button', 'veil-btn sm', '复制');
      copyButton.type = 'button';
      copyButton.onclick = () => copy([item.title, item.detail, '证据：' + (item.evidence || ''), item.hint || ''].join('\n'),
        '配置问题已复制。');
      host.append(makeRow([
        node('span', 'note-status ' + chip, item.level === 'unknown' ? '还没算' :
          item.level === 'error' ? '要处理' : item.level === 'warning' ? '超出/警告' : '提醒'),
        node('strong', '', item.title || ''), copyButton,
      ], [item.detail || '', item.hint || '']));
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
    const copyButton = node('button', 'veil-btn sm', '复制');
    copyButton.type = 'button';
    copyButton.onclick = () => copyReport(issue.id, data.hours);
    const traceButton = node('button', 'veil-btn sm', '这一轮');
    traceButton.type = 'button';
    traceButton.onclick = () => loadTrace(issue);
    const box = makeRow([
      node('time', '', when),
      node('span', 'note-status ' + (issue.severity === 'error' ? 'expired' : issue.severity === 'attention' ? 'active' : ''),
        issue.module_label || ''),
      node('strong', '', issue.title || ''), copyButton, traceButton,
    ], [issueBadges(issue)]);
    if (issue.detail) {
      const detail = String(issue.detail);
      if (detail.length > 140) {
        const fold = makeFold(detail.slice(0, 120) + '…（展开详情）', false);
        fold.append(node('pre', 'diag-log-pre', detail.slice(0, 1200)));
        box.append(fold);
      } else box.append(node('div', 'meta', detail));
    }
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

  function renderLinks() {
    const host = $('diag-links');
    if (!host) return;
    host.replaceChildren();
    const add = (label, hint, onClick, primary) => {
      const button = node('button', 'veil-btn sm' + (primary ? ' primary' : ''), label);
      button.type = 'button';
      if (hint) button.title = hint;
      button.onclick = onClick;
      host.append(button);
    };
    add('预算与上限管理', '查看实时支出、预留并修改每日/每月及模块预算', () => window.veilWorkspace.go('workspace-budget'), true);
    add('模型与中转站设置', '管理中转站接口、抓取模型与高级参数', () => window.veilWorkspace.go('more'), false);
    add('Brain 健康巡检', '执行只读记忆库健康检查', () => window.veilWorkspace.go('brain-health'), false);
    for (const item of links) {
      if (item.state === 'command') host.append(node('p', 'muted', item.name + ' · ' + item.hint));
      else if (item.state === 'page' && !['workspace-budget', 'brain-health'].includes(item.page)) {
        add(item.name, item.hint || '', () => window.veilWorkspace.go(item.page), false);
      }
    }
  }

  function traceLine(chain) {
    const box = $('diag-detail');
    if (!box) return;
    box.hidden = false;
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
    close.onclick = () => { box.hidden = true; };
    actions.append(close);
    box.append(actions);
  }

  function loadTrace(issue) {
    const query = issue.request_id ? 'request_id=' + encodeURIComponent(issue.request_id)
      : issue.run_id ? 'run_id=' + encodeURIComponent(issue.run_id)
        : issue.call_id ? 'call_id=' + encodeURIComponent(issue.call_id) : '';
    if (!query) return void notify('这条记录没有可跳转的关联 id。', 'error');
    fetchJson('/api/diagnostics/trace?' + query).then(body => {
      if (!body.chain) return void notify('查不到这一轮。', 'error');
      traceLine(body.chain);
    }).catch(error => notify('这一轮暂时读不到（' + (error && error.message ? error.message : '连接问题') + '）。', 'error'));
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
    const button = node('button', 'veil-btn sm', '查询日志');
    button.id = 'diag-query-btn';
    button.type = 'button';
    button.onclick = queryIssues;
    host.append(button);
  }

  function queryIssues() {
    ensureFilters();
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
    Promise.all([fetchJson('/api/diagnostics/overview'), fetchJson('/api/diagnostics/links')]).then(all => {
      const data = all[0] || {};
      links = (all[1] || {}).items || [];
      if (!data.generated_at) throw new Error('返回里没有 overview 数据');
      renderLinks();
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
  if ($('diag-refresh')) $('diag-refresh').onclick = load;
  if ($('diag-copy')) $('diag-copy').onclick = () => copyReport();
  ensureFilters();
  document.addEventListener('DOMContentLoaded', () => {
    if (document.body && document.body.dataset.currentPage === 'diagnostics') load();
  });
  setTimeout(() => {
    if (document.body && document.body.dataset.currentPage === 'diagnostics') load();
  }, 300);
})();
