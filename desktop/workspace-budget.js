/* Editable Budget Workspace backed by /api/budget/summary and /api/models limits. */
(() => {
  const categoryNames = {
    chat: '日常聊天',
    autonomy: '自主活动',
    glance: '瞄一眼',
    delegate: '委派任务',
    experience_memory: '经历整理',
    recall_judge: '想起判官',
    calendar_agreements: '日历约定',
    cognitive_consolidation: '认知巩固',
  };

  function formatCnyValue(value) {
    if (value == null || value === '') return null;
    const raw = String(value).trim();
    if (!raw) return null;
    const num = Number(raw);
    if (!Number.isFinite(num)) return raw;
    if (num === 0) return '0';
    // Convert scientific notation (e.g. 0E-8, 5E-7) to plain decimal text without trailing noise.
    if (/[eE][+-]?\d+$/.test(raw)) {
      const fixed = num.toFixed(8).replace(/(\.\d*?[1-9])0+$/, '$1').replace(/\.0+$/, '');
      return fixed === '-0' ? '0' : fixed;
    }
    if (raw.includes('.')) {
      const [whole, frac] = raw.split('.');
      if (frac.length > 2) {
        const trimmed = frac.replace(/0+$/, '');
        if (!trimmed) return whole;
        return `${whole}.${trimmed.length < 2 ? trimmed.padEnd(2, '0') : trimmed}`;
      }
    }
    return raw;
  }

  const currency = value => {
    const formatted = formatCnyValue(value);
    return formatted == null ? '—' : `¥${formatted}`;
  };

  const create = veilElement;

  function numberField(form, label, max, { min = '0', step = 'any', width = 96, required = true } = {}) {
    const field = create('label', 'budget-field', label);
    const input = document.createElement('input');
    Object.assign(input, { type: 'number', min, max, step, required });
    input.style.width = width + 'px';
    field.append(input);
    form.append(field);
    return input;
  }

  function saveControls(form, label, extraClass = '') {
    const button = create('button', 'veil-btn primary sm' + extraClass, label);
    button.type = 'submit';
    const note = create('small', 'budget-save-note');
    note.setAttribute('role', 'status');
    form.append(button, note);
    return { button, note };
  }

  function meterRatio(spent, limit) {
    const s = Number(spent);
    const l = Number(limit);
    if (!Number.isFinite(s) || !Number.isFinite(l) || l <= 0) return 0;
    return Math.max(0, Math.min(100, Math.round((s / l) * 100)));
  }

  window.renderWorkspaceBudget = function (host, request) {
    const mounted = host.children[0];
    if (mounted?.refreshBudget) return mounted.refreshBudget();
    const root = create('div', 'workspace-content budget-workspace');

    const summaryCard = create('article', 'veil-card');
    const head = create('div', 'veil-card-head');
    const titleWrap = create('div');
    const title = create('h3', '', '预算总览');
    const status = create('small', '', '正在读取本机账本…');
    status.setAttribute('role', 'status');
    titleWrap.append(title, status);
    const refresh = create('button', 'veil-btn sm', '刷新数据');
    refresh.type = 'button';
    head.append(titleWrap, refresh);

    const kpiGrid = create('div', 'kpi-grid budget-kpi-grid');

    const editForm = create('form', 'filter-bar budget-edit-box');
    const dailyInput = numberField(editForm, '每日消费上限 ¥', '1000', { min: '0.01', width: 104, required: false });
    const monthlyInput = numberField(editForm, '每月消费上限 ¥', '30000', { min: '0.01', width: 112, required: false });
    const globalSave = saveControls(editForm, '保存预算上限', ' workspace-budget-save');
    summaryCard.append(head, kpiGrid, editForm);

    const moduleSettings = create('details', 'veil-card diag-fold');
    moduleSettings.append(create('summary', '', '模块限额与频率'));
    const consCard = create('section');
    consCard.hidden = true;
    let consRevision = null;
    const consHead = create('div', 'veil-card-head');
    const consTitle = create('h3', '', '后台认知巩固 · 当前角色');
    const consBadge = create('span', 'veil-pill', '默认关闭');
    consHead.append(consTitle, consBadge);
    const consCost = create('p', 'budget-subnote');
    const consCounts = create('p', 'budget-subnote');
    const consForm = create('form', 'filter-bar budget-edit-box');
    const consEnLabel = create('label', 'mcp-switch');
    const consEnInput = document.createElement('input');
    consEnInput.type = 'checkbox';
    consEnInput.setAttribute('role', 'switch');
    consEnInput.setAttribute('aria-label', '启用后台巩固');
    const consEnTrack = create('span', 'mcp-switch-track');
    consEnTrack.setAttribute('aria-hidden', 'true');
    consEnLabel.append(consEnInput, consEnTrack);
    consForm.append(create('span', '', '启用后台巩固'), consEnLabel);
    const consInputs = {
      daily_budget_cny: numberField(consForm, '巩固日上限 ¥（0 暂停）', '5', { width: 92 }),
      interval_hours: numberField(consForm, '间隔（小时）', '168', { min: '1', step: '1', width: 76 }),
      max_runs_per_day: numberField(consForm, '每日最多次数', '12', { min: '1', step: '1', width: 76 }),
    };
    const dreamSave = saveControls(consForm, '保存巩固预算与频率');
    consCard.append(consHead, consCost, consCounts, consForm);

    const capHelp = window.veilSettingHelp('限额怎么算', '自主活动、瞄一眼、经历整理有独立日上限；其余模块共用总预算。', '自然醒与自主闹钟共用每日次数。剩余额度按剩余次数分给下一次；参考金额不是单次扣费上限，所有请求仍受总预算与预留限制。');

    const capForm = create('form', 'filter-bar budget-edit-box');
    const capInputs = {
      autonomy: numberField(capForm, '自主每日总额度 ¥', '1000'),
      daily_max_runs: numberField(capForm, '每日最多唤醒次数', '1000', { min: '1', step: '1' }),
      glance: numberField(capForm, '瞄一眼每日费用上限 ¥', '1000'),
    };
    const autonomyNote = create('p', 'budget-subnote');
    const categorySave = saveControls(capForm, '保存分类上限');

    const expForm = create('form', 'filter-bar budget-edit-box');
    const expInput = numberField(expForm, '经历整理每日费用上限 ¥', '1000');
    const experienceSave = saveControls(expForm, '保存经历整理上限');

    const usage = create('details', 'veil-card diag-fold');
    const catBody = create('div', 'workspace-content');
    usage.append(create('summary', '', '用量与缓存明细'), catBody);
    moduleSettings.append(consCard, capForm, autonomyNote, expForm, capHelp);
    root.append(summaryCard, usage, moduleSettings);
    host.replaceChildren(root);

    const saved = new Map();
    const fieldValue = field => field.type === 'checkbox' ? field.checked : field.value;
    const changed = fields => Object.fromEntries(Object.entries(fields).flatMap(([key, field]) =>
      saved.has(field) && fieldValue(field) !== saved.get(field) ? [[key, fieldValue(field)]] : []));
    const apply = (field, value) => {
      if (!saved.has(field) || fieldValue(field) === saved.get(field)) {
        if (field.type === 'checkbox') field.checked = value;
        else field.value = value;
      }
      saved.set(field, value);
    };
    const globalFields = { daily_cny: dailyInput, monthly_cny: monthlyInput };
    const experienceFields = { daily_budget_cny: expInput };
    const consolidationFields = { enabled: consEnInput, ...consInputs };

    let loadRevision = 0;
    async function load() {
      const revision = ++loadRevision;
      refresh.disabled = true;
      status.textContent = '正在读取本机账本…';
      try {
        const response = await request('/api/budget/summary');
        if (revision !== loadRevision) return;
        if (!response.ok) throw new Error('budget unavailable');
        const data = response.data;
        if (data?.schema_version !== 1 || !data.daily || !data.monthly || !Array.isArray(data.categories)) {
          throw new Error('budget payload unavailable');
        }
        status.textContent = data.ledger_unverified
          ? '账本存在待核实记录，付费请求已暂停'
          : '全部角色共用账本';

        // limit_cny includes today's approved raise; the editable field must show the base limit,
        // otherwise saving an untouched form folds the raise into the base and inflates the cap.
        const dailyBase = formatCnyValue(data.daily.base_limit_cny ?? data.daily.limit_cny);
        const monthlyBase = formatCnyValue(data.monthly.base_limit_cny ?? data.monthly.limit_cny);
        apply(dailyInput, dailyBase ?? '');
        apply(monthlyInput, monthlyBase ?? '');

        const dailyCapNote = `上限 ${currency(data.daily.limit_cny)} · 余额 ${currency(data.daily.remaining_cny)}`;

        kpiGrid.replaceChildren();
        for (const [label, spent, limit, subText] of [
          ['今日支出', data.daily.spent_cny, data.daily.limit_cny, dailyCapNote],
          ['本月支出', data.monthly.spent_cny, data.monthly.limit_cny, `上限 ${currency(data.monthly.limit_cny)} · 余额 ${currency(data.monthly.remaining_cny)}`],
          ['预留金额（待核对）', data.pending_cny, null, '结算前暂占可用额度'],
        ]) {
          const card = create('div');
          card.append(
            create('div', 'kpi-top', label),
            create('div', 'kpi-val', currency(spent)),
            create('div', 'kpi-sub', subText),
          );
          if (limit != null) {
            const meter = create('div', 'budget-meter');
            const fill = create('div', 'budget-seg-mem');
            fill.style.width = `${meterRatio(spent, limit)}%`;
            meter.append(fill);
            card.append(meter);
          }
          kpiGrid.append(card);
        }

        const cons = data.cognitive_consolidation;
        expForm.hidden = !data.experience_memory;
        if (data.experience_memory) apply(expInput, formatCnyValue(data.experience_memory.daily_budget_cny) ?? '1');
        consCard.hidden = !cons;
        if (cons) {
          const capText = formatCnyValue(cons.daily_cap_cny ?? '1') ?? '1';
          consRevision = typeof cons.settings_revision === 'number' ? cons.settings_revision : null;
          apply(consEnInput, Boolean(cons.enabled));
          apply(consInputs.daily_budget_cny, capText);
          apply(consInputs.interval_hours, String(cons.interval_hours ?? 24));
          apply(consInputs.max_runs_per_day, String(cons.max_runs_per_day ?? 2));
          consBadge.textContent = cons.enabled ? '已启用' : '已关闭';
          consBadge.className = `veil-pill ${cons.enabled ? 'good' : ''}`;
          consCost.textContent = '今日已用 ' + currency(cons.spent_cny)
            + ' · 预留金额 ' + currency(cons.pending_cny) + ' · 可用余额 '
            + currency(cons.remaining_cny) + ' · ' + (cons.status_text || (cons.enabled ? '已启用' : '已关闭'));
          consCounts.textContent = '今日运行 ' + (cons.runs_today ?? 0) + '/' + (cons.max_runs_per_day ?? 2)
            + ' 次 · 累计认知新增 ' + (cons.cognition_written ?? 0)
            + ' / 修订 ' + (cons.cognition_revised ?? 0);
        }

        catBody.replaceChildren();
        const activity = data.autonomy_limits || {};
        apply(capInputs.daily_max_runs, String(activity.daily_max_runs ?? ''));
        const nextWake = activity.wake_active ? '本次结束后更新还可醒来的次数和额度。'
          : `今日还可醒来 ${activity.remaining_runs ?? '—'} 次，下一轮工具预算约 ${currency(activity.next_run_budget_cny)}。`;
        autonomyNote.textContent = nextWake + (activity.max_tool_steps === 0 ? ' 自主按预算运行 · 瞄一眼最多 ' : ' 自主最多 ' + (activity.max_tool_steps ?? '—') + ' 步 · 瞄一眼最多 ') + (activity.glance_max_steps ?? '—') + ' 步。';
        for (const item of data.categories) {
          if (capInputs[item.id] && item.limit_cny != null) {
            apply(capInputs[item.id], formatCnyValue(item.limit_cny) ?? String(item.limit_cny));
          }
        }
        const grid = create('div', 'layer-list');
        if (data.categories.length) {
          for (const item of data.categories) {
            const box = create('div', 'layer-item');
            const top = create('div', 'layer-item-top');
            top.append(create('strong', '', categoryNames[item.id] || item.id), create('span', 'veil-pill', `支出 ${currency(item.spent_cny)}`));
            const sub = item.limit_cny != null
              ? `预留 ${currency(item.pending_cny)} · 独立日上限 ${currency(item.limit_cny)}`
              : `预留 ${currency(item.pending_cny)} · 共用总预算`;
            box.append(top, create('small', '', sub));
            grid.append(box);
          }
          catBody.append(grid);
        } else {
          catBody.append(create('p', '', '今日暂无分类结算明细，全部消费以总账本为准。'));
        }
        const breakdown = data.breakdown || [];
        catBody.append(create('h4', '', '按模型与线路'));
        if (!breakdown.length) {
          catBody.append(create('p', '', '账本暂无可汇总的模块与 Token 明细。'));
        } else {
          const filterRow = create('div', 'filter-bar');
          const filters = [
            ['date', '筛选日期', '全部日期（近 30 天）', day => day === data.day ? day + '（今天）' : day],
            ['category', '筛选模块', '全部模块', key => categoryNames[key] || key],
            ['model', '筛选模型', '全部模型', name => name],
          ].map(([key, label, all, display]) => {
            const select = create('select', 'veil-input');
            select.setAttribute('aria-label', label);
            const keys = new Set(breakdown.map(row => row[key]).filter(Boolean));
            for (const value of ['', ...keys]) {
              const option = create('option', '', value ? display(value) : all);
              option.value = value;
              select.append(option);
            }
            if (key === 'date' && keys.has(data.day)) select.value = data.day;
            filterRow.append(select);
            return [key, select];
          });
          const bdSummary = create('small', 'budget-subnote', '');
          const bdList = create('div', 'layer-list');
          catBody.append(filterRow, bdSummary, bdList);

          const cacheRatio = (hit, input) => input > 0
            ? `缓存命中 ${(hit * 100 / input).toFixed(0)}%（${hit.toLocaleString()} / ${input.toLocaleString()} 已核实输入 tokens）`
            : '缓存命中率暂无';

          const renderBreakdown = () => {
            const filtered = breakdown.filter(row =>
              filters.every(([key, select]) => !select.value || row[key] === select.value));
            let totalCached = 0;
            let totalCacheInput = 0;
            let totalCacheUnknown = 0;
            for (const r of filtered) {
              totalCached += Number(r.cached_tokens || 0);
              totalCacheInput += Number(r.cache_reported_input_tokens || 0);
              totalCacheUnknown += Number(r.cache_unknown_calls || 0);
            }
            bdSummary.textContent = `匹配 ${filtered.length} 组 · ${cacheRatio(totalCached, totalCacheInput)}`
              + (totalCacheUnknown ? ` · ${totalCacheUnknown} 次未知` : '');

            bdList.replaceChildren();
            if (!filtered.length) {
              bdList.append(create('p', '', '当前筛选条件下没有记录。'));
              return;
            }
            for (const r of filtered) {
              const box = create('div', 'layer-item');
              const top = create('div', 'layer-item-top');
              const modLabel = categoryNames[r.category] || r.category;
              top.append(
                create('strong', '', `${r.date} · ${modLabel} · ${r.model}${r.cache_route ? ` · 线路 ${r.cache_route}` : ''}`),
                create('span', 'veil-pill', `${currency(r.spent_cny)}（${r.calls || 0} 次）`)
              );
              const cacheText = cacheRatio(Number(r.cached_tokens || 0), Number(r.cache_reported_input_tokens || 0))
                + (r.cache_unknown_calls ? ` · ${r.cache_unknown_calls} 次未知` : '');
              const parts = [
                `输入 ${Number(r.prompt_tokens || 0).toLocaleString()} · 输出 ${Number(r.completion_tokens || 0).toLocaleString()} · ${cacheText}`,
              ];
              if (Number(r.estimated_calls || 0) > 0) {
                parts.push(`估算/恢复 ${r.estimated_calls} 次（约 ${Number(r.estimated_tokens || 0).toLocaleString()} tokens）`);
              }
              if (Number(r.pending_calls || 0) > 0) {
                parts.push(`预留 ${r.pending_calls} 笔 ${currency(r.pending_cny)}`);
              }
              box.append(top, create('small', '', parts.join(' · ')));
              bdList.append(box);
            }
          };

          for (const [, select] of filters) select.addEventListener('change', renderBreakdown);
          renderBreakdown();
        }
      } catch {
        if (revision === loadRevision) status.textContent = '暂时无法读取预算账本，请检查本机连接后重试。';
      } finally {
        if (revision === loadRevision) refresh.disabled = false;
      }
    }

    function bind(form, { button, note }, fields, url, body, success) {
      form.addEventListener('submit', async event => {
        event.preventDefault();
        const values = changed(fields);
        if (!Object.keys(values).length) {
          note.textContent = '没有改动。';
          return;
        }
        button.disabled = true;
        note.textContent = '正在保存…';
        try {
          const response = await request(url, body(values));
          const payload = response.data;
          const dream = fields === consolidationFields;
          if (!response.ok || (dream && !payload?.ok)) {
            if (dream && response.status === 409) await load();
            throw new Error(payload?.message || payload?.error || '保存失败');
          }
          // Only the values actually posted are now clean; edits made while saving survive the reload.
          for (const [key, value] of Object.entries(values)) saved.set(fields[key], value);
          note.textContent = success;
          await load();
        } catch (error) {
          note.textContent = error.message || '保存失败';
        } finally {
          button.disabled = false;
        }
      });
    }

    // /api/models replaces the pair of total caps, unlike the category endpoint's partial update.
    bind(editForm, globalSave, globalFields, '/api/models',
      () => ({ limits: { daily_cny: dailyInput.value, monthly_cny: monthlyInput.value } }), '预算上限已保存');
    bind(capForm, categorySave, capInputs, '/api/budget/category', limits => ({ limits }), '分类上限已保存。本次活动的参考额度不重算。');
    bind(expForm, experienceSave, experienceFields, '/api/experience-memory', values => values, '经历整理上限已保存');
    bind(consForm, dreamSave, consolidationFields, '/api/brain/consolidation/settings', values => ({
      values: Object.fromEntries(Object.entries(values).map(([key, value]) =>
        [key, key === 'enabled' ? value : Number(value)])),
      ...(consRevision === null ? {} : { expected_revision: consRevision }),
    }), '下次巩固周期生效，无需重启。');

    root.refreshBudget = () => { if (!refresh.disabled) return load(); };
    refresh.addEventListener('click', load);
    return load();
  };
})();
