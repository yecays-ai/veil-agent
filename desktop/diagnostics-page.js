/* Ticket 432: developer diagnostics page with explicit maintenance handoff.
   Loaded after chat.js, so api()/notify()/setPage()/openSnapshot() are available. */
(function () {
  var overview = null, links = [], budgetSummary = null, loading = false;
  var CATEGORY_LABELS = {
    chat: '日常聊天', autonomy: '自主活动', glance: '瞄一眼', delegate: '委派任务',
    experience_memory: '经历整理', recall_judge: '想起判官',
    calendar_agreements: '日历约定', cognitive_consolidation: '认知巩固'
  };

  function $(id) { return document.getElementById(id); }

  function node(tag, className, text) {
    var element = document.createElement(tag);
    if (className) element.className = className;
    if (text !== undefined && text !== null) element.textContent = String(text);
    return element;
  }

  function clear(host) { while (host && host.firstChild) host.removeChild(host.firstChild); }

  function formatCny(value) {
    if (value == null || value === '') return '0';
    var raw = String(value).trim();
    var num = Number(raw);
    if (!isFinite(num)) return raw;
    if (num === 0) return '0';
    if (/[eE][+-]?\d+$/.test(raw)) {
      var fixed = num.toFixed(8).replace(/(\.\d*?[1-9])0+$/, '$1').replace(/\.0+$/, '');
      return fixed === '-0' ? '0' : fixed;
    }
    if (raw.indexOf('.') >= 0) {
      var parts = raw.split('.');
      if (parts[1].length > 2) {
        var trimmed = parts[1].replace(/0+$/, '');
        if (!trimmed) return parts[0];
        return parts[0] + '.' + (trimmed.length < 2 ? trimmed.padEnd(2, '0') : trimmed);
      }
    }
    return raw;
  }

  function makeFold(summaryText, openByDefault) {
    var details = document.createElement('details');
    details.className = 'diag-fold';
    if (openByDefault) details.open = true;
    details.appendChild(node('summary', '', summaryText));
    return details;
  }

  // Ticket 432 review: a failed read must never look like "nothing is wrong".
  function fetchJson(path) {
    return api(path).then(function (response) {
      if (!response || response.ok !== true) {
        var status = response && response.status ? response.status : 0;
        var detail = response && response.json
          ? response.json().then(function (body) { return body && body.error; },
            function () { return ''; })
          : Promise.resolve('');
        return detail.then(function (message) {
          throw new Error(message || ('HTTP ' + status));
        });
      }
      return response.json();
    });
  }

  function renderFailure(message) {
    overview = null;
    links = [];
    budgetSummary = null;
    ['diag-system', 'diag-modules', 'diag-recovery', 'diag-cost', 'diag-config', 'diag-issues', 'diag-links'].forEach(function (id) {
      var host = $(id);
      if (!host) return;
      clear(host);
      host.appendChild(node('p', 'note-status expired', '诊断读取失败：' + message));
    });
    ['diag-modules-summary', 'diag-recovery-summary', 'diag-cost-summary', 'diag-config-summary', 'diag-issues-summary'].forEach(function (id) {
      var summary = $(id);
      if (summary) summary.textContent = '读取失败';
    });
    var version = $('diag-version');
    if (version) version.textContent = '';
    var detail = $('diag-detail');
    if (detail) { detail.hidden = true; clear(detail); }
    var state = $('diag-state');
    if (state) state.textContent = '诊断读取失败';
  }

  function shortTime(value) {
    if (!value) return '';
    var date = new Date(value);
    if (isNaN(date.getTime())) return String(value);
    var now = new Date();
    var sameDay = date.toDateString() === now.toDateString();
    var clock = String(date.getHours()).padStart(2, '0') + ':' + String(date.getMinutes()).padStart(2, '0');
    return sameDay ? clock : (date.getMonth() + 1) + '月' + date.getDate() + '日 ' + clock;
  }

  function kb(bytes) {
    var number = Number(bytes || 0);
    return number >= 1024 ? (number / 1024).toFixed(1) + ' KB' : Math.round(number) + ' B';
  }

  function copy(text, done) {
    var work = window.veilDesktop && window.veilDesktop.copyText
      ? window.veilDesktop.copyText(text)
      : navigator.clipboard.writeText(text);
    Promise.resolve(work).then(function () { notify(done || '已复制。'); },
      function () { notify('复制失败，请重试。', 'error'); });
  }

  function stateClass(state) {
    if (state === 'running' || state === 'connected') return 'note-status done';
    if (state === 'error') return 'note-status expired';
    if (state === 'attention' || state === 'paused' || state === 'connecting') return 'note-status active';
    return 'note-status';
  }

  function row() {
    var box = node('div', 'context-row');
    var head = node('div', 'head');
    box.appendChild(head);
    return { box: box, head: head };
  }

  function meta(box, text) {
    if (!text) return;
    box.appendChild(node('div', 'meta', text));
  }

  function renderService(data) {
    var host = $('diag-system');
    if (!host) return;
    clear(host);
    var service = data.service || {};
    var memory = service.memory || {};
    var memoryText = memory.percent !== undefined
      ? memory.percent + '%（可用 ' + kb(memory.free) + ' / 共 ' + kb(memory.total) + '）'
      : (memory.load1 !== undefined ? 'load ' + memory.load1 : '未知');

    var summaryRows = [
      ['服务', (service.stopped ? '已停止' : service.ready ? '运行中' : '启动中')
        + (service.uptime_seconds ? ' · 已运行 ' + Math.floor(service.uptime_seconds / 60) + ' 分' : '')
        + (service.started_at ? ' · 上次启动 ' + shortTime(service.started_at) : '')],
      ['当前模型', (service.model || '未配置') + ' · 提交 ' + (service.commit || '未知') + '（' + (service.branch || '?') + '）'],
    ];
    summaryRows.forEach(function (pair) {
      var item = row();
      item.head.appendChild(node('strong', '', pair[0]));
      item.head.appendChild(node('span', 'meta', pair[1]));
      host.appendChild(item.box);
    });

    var hasCrash = Boolean(service.traceback || service.error_file);
    var detailFold = makeFold(hasCrash ? '系统环境与崩溃记录（有记录）' : '展开环境、数据大小与崩溃详情', hasCrash);
    var detailRows = [
      ['版本', (service.commit || '未知') + '（' + (service.branch || '?') + '）· 远端 ' + (service.remote_commit || '未知')],
      ['系统', (service.platform || '?') + ' · ' + (service.cpu_count || '?') + ' 核 · 内存 ' + memoryText],
      ['数据', (service.data_bytes_complete === false ? '至少 ' : '') + kb(service.data_bytes)
        + ' · Python ' + (service.python || '?')],
      ['崩溃', service.error_file || '无记录']
    ];
    if (service.traceback) detailRows.push(['崩溃栈帧', service.traceback]);
    detailRows.forEach(function (pair) {
      var item = row();
      item.head.appendChild(node('strong', '', pair[0]));
      item.head.appendChild(node('span', 'meta', pair[1]));
      detailFold.appendChild(item.box);
    });
    host.appendChild(detailFold);

    var version = $('diag-version');
    if (version) version.textContent = shortTime(data.generated_at);
  }

  function renderModules(data) {
    var host = $('diag-modules');
    if (!host) return;
    clear(host);
    var modules = Array.isArray(data.modules) ? data.modules : [];
    var attention = modules.filter(function (m) {
      return m.state === 'attention' || m.state === 'error';
    });
    var summary = $('diag-modules-summary');
    if (summary) {
      summary.textContent = attention.length ? attention.length + ' 个需要注意' : '全部正常或空闲（共 ' + modules.length + ' 个）';
    }

    function buildModuleRow(module, showEvidenceInline) {
      var item = row();
      item.head.appendChild(node('strong', '', module.name));
      item.head.appendChild(node('span', stateClass(module.state), module.state_label));
      if (module.last_ok_at) item.head.appendChild(node('time', '', '正常 ' + shortTime(module.last_ok_at)));
      if (module.last_fail_at) item.head.appendChild(node('time', '', '失败 ' + shortTime(module.last_fail_at)));
      if (module.reason) meta(item.box, module.reason);
      if (Array.isArray(module.upstream_issues) && module.upstream_issues.length) {
        meta(item.box, '上游影响：' + module.upstream_issues.join('、'));
      } else if (Array.isArray(module.depends_on_labels) && module.depends_on_labels.length) {
        meta(item.box, '依赖：' + module.depends_on_labels.join('、'));
      }
      if (module.evidence) {
        if (showEvidenceInline) {
          var evidence = node('div', 'meta', '依据：' + module.evidence);
          evidence.title = module.dependency_note || module.evidence || '';
          item.box.appendChild(evidence);
        } else {
          var evFold = makeFold('查看状态依据', false);
          evFold.appendChild(node('div', 'meta', module.evidence));
          item.box.appendChild(evFold);
        }
      }
      return item.box;
    }

    var priority = [];
    var calm = [];
    modules.forEach(function (module) {
      if (module.state === 'error' || module.state === 'attention' || module.state === 'paused' || module.state === 'connecting' || (module.upstream_issues && module.upstream_issues.length)) {
        priority.push(module);
      } else {
        calm.push(module);
      }
    });

    priority.forEach(function (module) { host.appendChild(buildModuleRow(module, true)); });
    if (calm.length) {
      if (!priority.length) {
        calm.forEach(function (module) { host.appendChild(buildModuleRow(module, false)); });
      } else {
        var calmFold = makeFold('其余 ' + calm.length + ' 个正常 / 空闲模块', false);
        calm.forEach(function (module) { calmFold.appendChild(buildModuleRow(module, false)); });
        host.appendChild(calmFold);
      }
    }
  }

  function openMemoryReview() {
    var panel = $('diag-memory-review'), host = $('diag-memory-review-list');
    if (!panel.open) {
      document.body.appendChild(panel);
      panel.showModal();
      $('diag-memory-review-title').focus();
    }
    clear(host);
    host.appendChild(node('p', 'muted', '正在读取草稿…'));
    fetchJson('/api/diagnostics/memory-review').then(function (data) {
      clear(host);
      var reasons = {
        'legacy record has no source window': '没有可定位的原聊天，不能安全补写。',
        'missing source window or title': '缺原聊天或标题，不能安全补写。',
        'missing source version': '缺少当时的记忆版本，不能覆盖现在的记忆。',
        'target changed since the draft': '原记忆后来已修改，请打开现有记忆对照。',
        'draft still fails quality review': '这份草稿没通过检查，未写进记忆。',
        'draft fails safety or length review': '草稿未通过安全或长度检查。'
      };
      var items = data.items || [];
      if (!items.length) host.appendChild(node('p', 'muted', '没有待核查的记忆草稿。'));
      items.forEach(function (item) {
        var box = row(), buttons = node('div', 'inline-controls');
        box.head.appendChild(node('strong', '', item.title || (item.memory_id ? '现有记忆的更新草稿' : '未写入的新记忆草稿')));
        if (item.time) box.head.appendChild(node('time', '', shortTime(item.time)));
        meta(box.box, reasons[item.reason] || (item.status === 'needs-source' ?
          '没有可定位的原聊天，不能安全补写。' : '未通过自动整理，原记忆没有被覆盖。'));
        if (item.message_count) meta(box.box, '保留 ' + item.message_count + ' 条来源记录的引用。');
        if (item.draft) {
          var draft = node('details');
          draft.append(node('summary', '', '查看草稿'), node('pre', 'reader-why', item.draft));
          box.box.appendChild(draft);
          var copyDraft = node('button', 'veil-btn sm', '复制草稿');
          copyDraft.onclick = function () { copy(item.draft, '草稿已复制，原记忆没有改动。'); };
          buttons.appendChild(copyDraft);
        }
        if (item.memory_id && window.veilWorkspace?.openMemory) {
          var target = node('button', 'veil-btn sm', '打开现有记忆');
          target.onclick = function () { panel.close(); window.veilWorkspace.openMemory(item.memory_id); };
          buttons.appendChild(target);
        }
        var dismiss = node('button', 'veil-btn sm', '不采用这条草稿');
        dismiss.onclick = async function () {
          if (!window.confirm('将这条草稿移出待核查；不会删除或修改正式记忆。')) return;
          dismiss.disabled = true;
          try {
            var response = await api('/api/diagnostics/memory-review', {
              source_key: item.source_key, ref: item.ref, action: 'dismiss'
            });
            if (!response.ok) throw new Error((await response.json()).error || '关闭草稿失败');
            openMemoryReview();
            if (document.body.dataset.currentPage === 'diagnostics') load();
          } catch (error) {
            notify(error.message, 'error');
            dismiss.disabled = false;
          }
        };
        buttons.appendChild(dismiss);
        box.box.appendChild(buttons);
        host.appendChild(box.box);
      });
    }).catch(function (error) {
      clear(host);
      host.appendChild(node('p', 'muted', error.message || '读取失败，请重试。'));
      var retry = node('button', 'veil-btn sm', '重新读取');
      retry.onclick = openMemoryReview;
      host.appendChild(retry);
    });
  }
  window.openMemoryReview = openMemoryReview;

  function renderRecovery(data) {
    var host = $('diag-recovery');
    if (!host) return;
    clear(host);
    var rec = data.recovery || {};
    var autoItems = Array.isArray(rec.auto_recovered) ? rec.auto_recovered : [];
    var manualItems = Array.isArray(rec.manual_actions) ? rec.manual_actions : [];
    var summary = $('diag-recovery-summary');
    if (summary) {
      summary.textContent = '待人工 ' + manualItems.length + ' 项 · 自动恢复 ' + autoItems.length + ' 项';
    }
    var handoffs = Array.isArray(data.maintenance) ? data.maintenance : [];
    handoffs.forEach(function (item) {
      var box = row();
      box.head.appendChild(node('span', 'note-status active', item.handled_at ? '已接管 · 待解决' : '待接管'));
      box.head.appendChild(node('strong', '', item.text));
      if (item.source === 'experience_review') {
        var review = node('button', 'veil-btn sm primary', '查看待核查条目');
        review.onclick = openMemoryReview;
        box.head.appendChild(review);
      }
      if (!item.handled_at && item.source !== 'experience_review') {
        var take = node('button', 'veil-btn sm primary', '接管');
        take.type = 'button';
        take.onclick = async function () {
          take.disabled = true;
          try {
            var response = await api('/api/diagnostics/handoff', {id: item.id});
            if (!response.ok) throw new Error((await response.json()).error || '接管失败');
            await load();
          } catch (error) {
            notify(error.message, 'error');
            take.disabled = false;
          }
        };
        box.head.appendChild(take);
      }
      host.appendChild(box.box);
    });
    var unknownActions = Array.isArray(data.unverified_actions) ? data.unverified_actions : [];
    unknownActions.forEach(function (item) {
      var box = row();
      box.head.appendChild(node('strong', '', item.tool + ' · ' + (item.target || '原工具回执')));
      box.head.appendChild(node('time', '', shortTime(item.time)));
      var evidence = node('input', 'veil-input');
      evidence.placeholder = '核实依据，如目标的最新回执';
      evidence.setAttribute('aria-label', '核实依据');
      evidence.maxLength = 400;
      box.box.appendChild(evidence);
      [['确认已执行', 'executed'], ['确认未执行', 'not_executed']].forEach(function (pair) {
        var button = node('button', 'veil-btn sm', pair[0]);
        button.type = 'button';
        button.onclick = async function () {
          if (!evidence.value.trim()) { evidence.focus(); return; }
          button.disabled = true;
          try {
            var response = await api('/api/diagnostics/verify-tool', {
              request_id: item.request_id, call_id: item.call_id, outcome: pair[1], evidence: evidence.value
            });
            if (!response.ok) throw new Error((await response.json()).error || '保存核实结果失败');
            await load();
          } catch (error) {
            notify(error.message, 'error');
            button.disabled = false;
          }
        };
        box.box.appendChild(button);
      });
      host.appendChild(box.box);
    });
    if (!autoItems.length && !manualItems.length && !handoffs.length && !unknownActions.length) {
      host.appendChild(node('p', 'muted', '当前没有自动恢复记录或需要人工处理的问题。'));
      return;
    }
    manualItems.forEach(function (item) {
      var box = row();
      box.head.appendChild(node('span', 'note-status ' + (item.severity === 'error' ? 'expired' : 'active'), '待人工'));
      box.head.appendChild(node('strong', '', (item.module ? item.module + ' · ' : '') + (item.title || '')));
      if (item.time) box.head.appendChild(node('time', '', shortTime(item.time)));
      if (item.page) {
        var btn = node('button', 'veil-btn sm primary', '去处理');
        btn.type = 'button';
        btn.onclick = (item.page === 'brain-health' && String(item.title).includes('经历整理有')) ?
          openMemoryReview : function () { window.veilWorkspace.go(item.page); };
        box.head.appendChild(btn);
      }
      if (item.detail) meta(box.box, item.detail);
      host.appendChild(box.box);
    });

    function buildAutoRow(item) {
      var box = row();
      box.head.appendChild(node('span', 'note-status done', '自动恢复'));
      box.head.appendChild(node('strong', '', (item.module ? item.module + ' · ' : '') + (item.title || '')));
      if (item.time) box.head.appendChild(node('time', '', shortTime(item.time)));
      if (item.detail) meta(box.box, item.detail);
      return box.box;
    }

    autoItems.slice(0, 3).forEach(function (item) {
      host.appendChild(buildAutoRow(item));
    });
    if (autoItems.length > 3) {
      var autoFold = makeFold('展开其余 ' + (autoItems.length - 3) + ' 条自动恢复记录', false);
      autoItems.slice(3).forEach(function (item) { autoFold.appendChild(buildAutoRow(item)); });
      host.appendChild(autoFold);
    }
  }

  function renderCostAndBrain(data, budget) {
    var host = $('diag-cost');
    if (!host) return;
    clear(host);
    var summary = $('diag-cost-summary');
    var bh = data.brain_health || {};
    var bhRow = row();
    var bhSum = bh.summary || {};
    var bhStatus = bh.scheduler && bh.scheduler.status === 'error'
      ? '定时巡检异常'
      : (bhSum.status_label || (bh.scanned_at ? '已完成' : '尚未巡检'));
    bhRow.head.appendChild(node('strong', '', 'Brain P5 巡检'));
    bhRow.head.appendChild(node('span', stateClass(
      bh.scheduler && bh.scheduler.status === 'error' ? 'error' :
        (bhSum.error_count ? 'error' : (bhSum.warn_count || bh.incomplete ? 'attention' : 'observed'))
    ), bhStatus));
    var bhBtn = node('button', 'veil-btn sm', '打开 Brain 巡检');
    bhBtn.type = 'button';
    bhBtn.onclick = function () { window.veilWorkspace.go('brain-health'); };
    bhRow.head.appendChild(bhBtn);
    meta(bhRow.box, '调度：' + (bh.enabled === false ? '已关闭' : (bh.schedule || 'daily_night'))
      + (bh.scanned_at ? ' · 上次巡检 ' + shortTime(bh.scanned_at) : ''));
    host.appendChild(bhRow.box);

    if (budget && budget.daily) {
      var dayRows = (Array.isArray(budget.breakdown) ? budget.breakdown : []).filter(function (r) {
        return r.date === budget.day;
      });
      var spentToday = formatCny(budget.daily.spent_cny);
      var limitToday = formatCny(budget.daily.limit_cny);
      if (summary) summary.textContent = '今日 ¥' + spentToday + ' / ¥' + limitToday;
      var totalRow = row();
      totalRow.head.appendChild(node('strong', '', '今日账本汇总'));
      totalRow.head.appendChild(node('span', 'note-status ' + (budget.ledger_unverified ? 'expired' : 'done'),
        budget.ledger_unverified ? '待核实（已暂停付费）' : '¥' + spentToday + ' / ¥' + limitToday));
      var budgetBtn = node('button', 'veil-btn sm primary', '预算管理与明细');
      budgetBtn.type = 'button';
      budgetBtn.onclick = function () { window.veilWorkspace.go('workspace-budget'); };
      totalRow.head.appendChild(budgetBtn);
      meta(totalRow.box, '本月 ¥' + formatCny(budget.monthly ? budget.monthly.spent_cny : 0)
        + ' · 预留金额 ¥' + formatCny(budget.pending_cny || 0));
      host.appendChild(totalRow.box);

      if (dayRows.length) {
        var costFold = makeFold('展开今日模块 × 模型明细（' + dayRows.length + ' 组）', false);
        dayRows.slice(0, 12).forEach(function (r) {
          var bRow = row();
          bRow.head.appendChild(node('strong', '', (CATEGORY_LABELS[r.category] || r.category) + ' · ' + r.model));
          bRow.head.appendChild(node('span', 'note-status', '¥' + formatCny(r.spent_cny) + ' · ' + (r.calls || 0) + ' 次'));
          var cacheInfo = Number(r.cache_reported_calls || 0) > 0
            ? '缓存 ' + Number(r.cached_tokens || 0).toLocaleString()
            : (Number(r.cache_unknown_calls || 0) > 0 ? '缓存未知(' + r.cache_unknown_calls + '次)' : '缓存 0/未知');
          meta(bRow.box, '输入 ' + Number(r.prompt_tokens || 0).toLocaleString()
            + ' · 输出 ' + Number(r.completion_tokens || 0).toLocaleString()
            + ' · ' + cacheInfo
            + (Number(r.estimated_calls || 0) > 0 ? ' · 含估算 ' + r.estimated_calls + ' 次' : ''));
          costFold.appendChild(bRow.box);
        });
        host.appendChild(costFold);
      }
    } else {
      if (summary) summary.textContent = '账本未读取';
      var fallbackRow = row();
      fallbackRow.head.appendChild(node('strong', '', '费用账本'));
      var openBudget = node('button', 'veil-btn sm', '打开预算与明细页');
      openBudget.type = 'button';
      openBudget.onclick = function () { window.veilWorkspace.go('workspace-budget'); };
      fallbackRow.head.appendChild(openBudget);
      host.appendChild(fallbackRow.box);
    }
  }

  function renderConfig(data) {
    var host = $('diag-config');
    if (!host) return;
    clear(host);
    var items = data.config || [];
    var summary = $('diag-config-summary');
    if (summary) summary.textContent = items.length ? items.length + ' 条需关注' :
      (data.generated_at ? '未发现问题' : '还没算过');
    if (!items.length) {
      host.appendChild(node('p', 'muted', '没有发现配置问题（工具预算需发生过一次真实请求后计算）。'));
      return;
    }
    items.forEach(function (item) {
      var box = row();
      var chip = item.level === 'error' ? 'expired' : item.level === 'warning' ? 'active' : '';
      box.head.appendChild(node('span', 'note-status ' + chip, item.level === 'unknown' ? '还没算' :
        item.level === 'error' ? '要处理' : item.level === 'warning' ? '超出/警告' : '提醒'));
      box.head.appendChild(node('strong', '', item.title || ''));
      var copyButton = node('button', 'veil-btn sm', '复制');
      copyButton.type = 'button';
      copyButton.onclick = function () {
        copy([item.title, item.detail, '证据：' + (item.evidence || ''), item.hint || ''].join('\n'),
          '配置问题已复制。');
      };
      box.head.appendChild(copyButton);
      meta(box.box, item.detail || '');
      meta(box.box, item.hint || '');
      host.appendChild(box.box);
    });
  }

  function issueBadges(issue) {
    var parts = [];
    if (issue.confirmed === false) parts.push('可能关联，未经确认');
    if (issue.recovery === 'confirmed') parts.push('已恢复');
    else if (issue.confirmed !== false) parts.push('恢复未知');
    if (issue.denial) parts.push(issue.denial.label + (issue.denial.confidence === 'exact' ? '' : '（按文案判断）'));
    return parts.join(' · ');
  }

  function renderIssues(data, totalOverride) {
    var host = $('diag-issues');
    if (!host) return;
    clear(host);
    var hoursSelect = $('diag-hours');
    var activeHours = (hoursSelect && hoursSelect.value) || data.hours || 72;
    var items = (data.issues || []).filter(function (item) {
      return item.severity !== 'info' || item.kind === 'denial';
    }).slice(0, 60);
    var summary = $('diag-issues-summary');
    var countVal = typeof totalOverride === 'number'
      ? totalOverride
      : (data.counts && data.counts.issues ? data.counts.issues : items.length);
    if (summary) summary.textContent = countVal + ' 条记录';
    if (!items.length) {
      host.appendChild(node('p', 'muted', '最近 ' + activeHours + ' 小时没有匹配的异常。'));
      return;
    }

    function buildIssueRow(issue) {
      var box = row();
      var when = shortTime(issue.time);
      if (!when) when = issue.observed_at
        ? ('时间未知 · 本次运行内 ' + shortTime(issue.observed_at) + ' 看到') : '时间未知';
      box.head.appendChild(node('time', '', when));
      box.head.appendChild(node('span', 'note-status ' + (issue.severity === 'error' ? 'expired' :
        issue.severity === 'attention' ? 'active' : ''), issue.module_label || ''));
      box.head.appendChild(node('strong', '', issue.title || ''));
      var copyButton = node('button', 'veil-btn sm', '复制');
      copyButton.type = 'button';
      copyButton.onclick = function () {
        var hoursEl = $('diag-hours');
        var copyHours = (hoursEl && hoursEl.value) ? hoursEl.value : String(data.hours || 72);
        var url = '/api/diagnostics/report?scope=issue&id=' + encodeURIComponent(issue.id);
        if (copyHours !== '72') url += '&hours=' + encodeURIComponent(copyHours);
        fetchJson(url)
          .then(function (body) {
            if (!body.text) throw new Error('empty');
            copy(body.text, '这条异常已复制。');
          })
          .catch(function () { notify('这条暂时复制不了。', 'error'); });
      };
      box.head.appendChild(copyButton);
      var traceButton = node('button', 'veil-btn sm', '这一轮');
      traceButton.type = 'button';
      traceButton.onclick = function () { loadTrace(issue); };
      box.head.appendChild(traceButton);
      var badges = issueBadges(issue);
      if (badges) meta(box.box, badges);
      if (issue.detail) {
        var detailStr = String(issue.detail);
        if (detailStr.length > 140) {
          var fold = makeFold(detailStr.slice(0, 120) + '…（展开详情）', false);
          fold.appendChild(node('pre', 'diag-log-pre', detailStr.slice(0, 1200)));
          box.box.appendChild(fold);
        } else {
          meta(box.box, detailStr);
        }
      }
      return box.box;
    }

    items.slice(0, 8).forEach(function (issue) {
      host.appendChild(buildIssueRow(issue));
    });
    if (items.length > 8) {
      var moreFold = makeFold('展开其余 ' + (items.length - 8) + ' 条异常日志', false);
      items.slice(8).forEach(function (issue) {
        moreFold.appendChild(buildIssueRow(issue));
      });
      host.appendChild(moreFold);
    }
  }

  function renderLinks() {
    var host = $('diag-links');
    if (!host) return;
    clear(host);

    function addShortcut(label, hint, onClick, primary) {
      var btn = node('button', 'veil-btn sm' + (primary ? ' primary' : ''), label);
      btn.type = 'button';
      if (hint) btn.title = hint;
      btn.onclick = onClick;
      host.appendChild(btn);
    }

    addShortcut('预算与上限管理', '查看实时支出、预留并修改每日/每月及模块预算', function () { window.veilWorkspace.go('workspace-budget'); }, true);
    addShortcut('模型与中转站设置', '管理中转站接口、抓取模型与高级参数', function () { window.veilWorkspace.go('more'); }, false);
    addShortcut('Brain 健康巡检', '执行只读记忆库健康检查', function () { window.veilWorkspace.go('brain-health'); }, false);

    links.forEach(function (item) {
      if (item.state === 'ready' && item.url) {
        addShortcut(item.name, item.hint || '', function () {
          if (window.veilDesktop && window.veilDesktop.openMaintenance) {
            window.veilDesktop.openMaintenance(item.id).then(function (ok) {
              if (!ok) notify('打不开这个地址。', 'error');
            });
          } else {
            notify('这个版本还不支持打开外部维护页。', 'error');
          }
        }, false);
      } else if (item.state === 'page' && item.page !== 'workspace-budget' && item.page !== 'brain-health') {
        addShortcut(item.name, item.hint || '', function () { window.veilWorkspace.go(item.page); }, false);
      }
    });
  }

  function traceLine(chain) {
    var box = $('diag-detail');
    if (!box) return;
    box.hidden = false;
    clear(box);
    var head = node('h3', '', '这一轮发生了什么');
    box.appendChild(head);
    if (chain.confirmed === false) {
      box.appendChild(node('p', 'note-status active',
        '可能关联，未经确认：这条记录没有关联 id，不能断定属于哪一轮。'));
    }
    var reply = node('div', 'muted', chain.request_id ? ('request ' + chain.request_id) : '');
    if (chain.request_ids && chain.request_ids.length > 1)
      reply.textContent += '（这次唤醒共 ' + chain.request_ids.length + ' 个请求）';
    if (chain.run_id) reply.textContent += (reply.textContent ? ' · ' : '') + 'run ' + chain.run_id;
    box.appendChild(reply);

    var steps = [];
    if (chain.messages && chain.messages.length) {
      steps.push('你这条消息：' + chain.messages.filter(function (m) { return m.user === true; }).length +
        ' 条（只显示字数，正文不进诊断页）');
    } else if (chain.note) {
      steps.push(chain.note);
    } else if (chain.run_id) {
      steps.push('这次唤醒没有单独的聊天消息（只记了它自己发起的请求）。');
    }
    if (chain.autonomy) {
      steps.push('自主活动：' + (chain.autonomy.result || '?') + ' · ' +
        (chain.autonomy.result_reason || '').slice(0, 160));
    }
    if (chain.recall) {
      var recall = chain.recall;
      steps.push('召回：记忆库 ' + (recall.ombre || []).length + ' 条 · 不可见 ' +
        (recall.hidden || []).length + ' · 判官选 ' + ((recall.judge || {}).picked || []).length +
        ' · 注入 ' + (recall.injected || []).length +
        ((recall.budget_dropped || []).length ? ' · 预算裁掉 ' + recall.budget_dropped.length : '') +
        (recall.failure ? ' · 失败于 ' + recall.failure : ''));
    }
    (chain.model_calls || []).forEach(function (call, index) {
      steps.push('模型请求 ' + (call.step || index + 1) + '：' +
        (call.sent === false ? '未发送（预检）' : (call.usage_status || '已发送')) +
        (call.latency_seconds ? ' · ' + call.latency_seconds + ' 秒' : '') +
        (call.finish_reason ? ' · ' + call.finish_reason : ''));
    });
    (chain.tools || []).forEach(function (tool) {
      steps.push('工具 ' + (tool.tool || '?') + '：' + (tool.state || '?') +
        (tool.call_id ? ' · ' + tool.call_id : ''));
    });
    var list = node('div', 'context-list');
    steps.forEach(function (text) { list.appendChild(node('div', 'meta', text)); });
    box.appendChild(list);

    var actions = node('div', 'diag-actions');
    if (chain.request_id) {
      var snapshot = node('button', 'veil-btn sm', '打开这一轮的请求快照');
      snapshot.type = 'button';
      snapshot.onclick = function () { window.veilWorkspace.go('instructions', 'request:' + chain.request_id); };
      actions.appendChild(snapshot);
    }
    var close = node('button', 'veil-btn sm', '收起');
    close.type = 'button';
    close.onclick = function () { box.hidden = true; };
    actions.appendChild(close);
    box.appendChild(actions);
  }

  function loadTrace(issue) {
    var query = issue.request_id ? 'request_id=' + encodeURIComponent(issue.request_id)
      : issue.run_id ? 'run_id=' + encodeURIComponent(issue.run_id)
        : issue.call_id ? 'call_id=' + encodeURIComponent(issue.call_id) : '';
    if (!query) {
      notify('这条记录没有可跳转的关联 id。', 'error');
      return;
    }
    fetchJson('/api/diagnostics/trace?' + query).then(function (body) {
      if (!body.chain) {
        notify('查不到这一轮。', 'error');
        return;
      }
      traceLine(body.chain);
    }).catch(function (error) {
      notify('这一轮暂时读不到（' + (error && error.message ? error.message : '连接问题') + '）。', 'error');
    });
  }

  function ensureFilters() {
    var host = $('diag-filters');
    if (!host || host.dataset.ready === '1') return;
    host.dataset.ready = '1';
    function makeSelect(id, label, options, defaultVal) {
      var wrap = node('label', 'muted', label + ' ');
      var sel = document.createElement('select');
      sel.id = id;
      sel.setAttribute('aria-label', label);
      options.forEach(function (pair) {
        var opt = node('option', '', pair[1]);
        opt.value = pair[0];
        if (pair[0] === defaultVal) opt.selected = true;
        sel.appendChild(opt);
      });
      sel.onchange = queryIssues;
      wrap.appendChild(sel);
      host.appendChild(wrap);
    }
    makeSelect('diag-hours', '时间范围', [
      ['24', '最近 24 小时'], ['72', '最近 72 小时'], ['168', '最近 7 天'], ['720', '最近 30 天']
    ], '72');
    makeSelect('diag-module', '模块筛选', [
      ['', '全部模块'], ['model', '模型接口'], ['tools', '工具执行'], ['mcp', 'MCP 服务'],
      ['autonomy', '自主活动'], ['memory', '记忆'], ['memory_tidy', '记忆后台整理'],
      ['consolidation', '认知巩固'], ['brain_health', 'Brain 健康巡检'],
      ['runtime', '运行安全摘要'], ['chat', '聊天服务']
    ], '');
    var qbtn = node('button', 'veil-btn sm', '查询日志');
    qbtn.id = 'diag-query-btn';
    qbtn.type = 'button';
    qbtn.onclick = queryIssues;
    host.appendChild(qbtn);
  }

  function queryIssues() {
    ensureFilters();
    var hoursEl = $('diag-hours');
    var modEl = $('diag-module');
    var hours = (hoursEl && hoursEl.value) ? hoursEl.value : '72';
    var mod = (modEl && modEl.value) ? modEl.value : '';
    var path = '/api/diagnostics/issues?hours=' + encodeURIComponent(hours) + '&limit=120';
    if (mod) path += '&module=' + encodeURIComponent(mod);
    var summary = $('diag-issues-summary');
    if (summary) summary.textContent = '查询中…';
    fetchJson(path).then(function (body) {
      renderIssues({ issues: body.items || [], hours: Number(hours) }, body.total);
    }).catch(function (error) {
      notify('异常日志查询失败（' + (error && error.message ? error.message : '连接问题') + '）。', 'error');
    });
  }

  function load() {
    if (loading) return;
    loading = true;
    ensureFilters();
    var state = $('diag-state');
    if (state) state.textContent = '读取中…';
    Promise.all([
      fetchJson('/api/diagnostics/overview'),
      fetchJson('/api/diagnostics/links'),
      fetchJson('/api/budget/summary').catch(function () { return null; })
    ]).then(function (all) {
      overview = all[0] || {};
      links = (all[1] || {}).items || [];
      budgetSummary = all[2] || null;
      if (!overview.generated_at) throw new Error('返回里没有 overview 数据');
      renderLinks();
      renderRecovery(overview);
      renderModules(overview);
      renderCostAndBrain(overview, budgetSummary);
      renderConfig(overview);
      var hoursEl = $('diag-hours');
      var modEl = $('diag-module');
      var customFilter = (hoursEl && hoursEl.value && hoursEl.value !== '72') || (modEl && modEl.value);
      if (customFilter) queryIssues();
      else renderIssues(overview);
      renderService(overview);
      if (state) state.textContent = '更新于 ' + shortTime(overview.generated_at);
    }).catch(function (error) {
      renderFailure(error && error.message ? error.message : '连接问题');
      notify('诊断读取失败；聊天和其他页面不受影响。', 'error');
    }).then(function () { loading = false; });
  }

  function copyReport() {
    var button = $('diag-copy');
    if (button) button.disabled = true;
    var hoursEl = $('diag-hours');
    var hours = (hoursEl && hoursEl.value) ? hoursEl.value : '72';
    var req = hours === '72'
      ? fetchJson('/api/diagnostics/report?scope=overview&hours=72')
      : fetchJson('/api/diagnostics/report?scope=overview&hours=' + encodeURIComponent(hours));
    req
      .then(function (body) {
        if (!body.text) throw new Error('empty');
        copy(body.text, '诊断报告已复制（不含聊天和记忆正文）。');
      })
      .catch(function () { notify('报告暂时生成不了。', 'error'); })
      .then(function () { if (button) button.disabled = false; });
  }

  window.diagnosticsRenderStatus = function (status) {
    var runtime = status.runtime_status || {};
    $('runtime-status').textContent = runtime.message || $('service-status').textContent;
    $('runtime-details').hidden = !runtime.state || runtime.state === 'healthy';
    $('runtime-detail-text').textContent = $('runtime-details').hidden ? '' :
      [runtime.time, runtime.module + ' · ' + runtime.classification + ' · ' + runtime.code,
        runtime.action].filter(Boolean).join('\n');
    var attention = $('diagnostics-attention');
    var count = Number.isInteger(status.maintenance_attention) ? status.maintenance_attention : 0;
    attention.hidden = count <= 0;
    attention.parentElement.hidden = count <= 0;
    var label = count > 0 ? '诊断，' + count + ' 项待处理' : '诊断';
    attention.parentElement.setAttribute('aria-label', label);
    attention.parentElement.title = label;
  };
  window.diagnosticsLoad = load;
  if ($('diag-refresh')) $('diag-refresh').onclick = load;
  if ($('diag-copy')) $('diag-copy').onclick = copyReport;
  ensureFilters();

  document.addEventListener('DOMContentLoaded', function () {
    if (document.body && document.body.dataset.currentPage === 'diagnostics') load();
  });
  setTimeout(function () {
    if (document.body && document.body.dataset.currentPage === 'diagnostics') load();
  }, 300);
})();
