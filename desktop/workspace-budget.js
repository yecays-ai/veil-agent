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

  function create(tag, className, text) {
    const node = document.createElement(tag);
    if (className) node.className = className;
    if (text !== undefined && text !== null) node.textContent = String(text);
    return node;
  }

  function meterRatio(spent, limit) {
    const s = Number(spent);
    const l = Number(limit);
    if (!Number.isFinite(s) || !Number.isFinite(l) || l <= 0) return 0;
    return Math.max(0, Math.min(100, Math.round((s / l) * 100)));
  }

  window.renderWorkspaceBudget = function (host, request) {
    const root = create('div', 'workspace-content budget-workspace');

    // 1. Summary & editable total budget header card
    const summaryCard = create('article', 'veil-card');
    const head = create('div', 'veil-card-head');
    const titleWrap = create('div');
    const title = create('h3', '', '预算总览与每日/每月上限');
    const status = create('small', '', '正在读取本机账本…');
    status.setAttribute('role', 'status');
    titleWrap.append(title, status);
    const refresh = create('button', 'veil-btn sm', '刷新数据');
    refresh.type = 'button';
    head.append(titleWrap, refresh);

    const kpiGrid = create('div', 'kpi-grid budget-kpi-grid');

    const editForm = create('form', 'filter-bar budget-edit-box');
    const editTitle = create('span', 'budget-form-title', '可修改基础预算上限');
    const dailyLbl = create('label', 'budget-field', '每日消费上限 ¥');
    const dailyInput = document.createElement('input');
    dailyInput.type = 'number';
    dailyInput.min = '0.01';
    dailyInput.max = '1000';
    dailyInput.step = 'any';
    dailyInput.style.width = '104px';
    dailyLbl.append(dailyInput);

    const monthlyLbl = create('label', 'budget-field', '每月消费上限 ¥');
    const monthlyInput = document.createElement('input');
    monthlyInput.type = 'number';
    monthlyInput.min = '0.01';
    monthlyInput.max = '30000';
    monthlyInput.step = 'any';
    monthlyInput.style.width = '112px';
    monthlyLbl.append(monthlyInput);

    const saveBtn = create('button', 'veil-btn primary sm workspace-budget-save', '保存预算上限');
    saveBtn.type = 'submit';
    const saveNote = create('small', 'budget-save-note', '');
    saveNote.setAttribute('role', 'status');
    editForm.append(editTitle, dailyLbl, monthlyLbl, saveBtn, saveNote);
    summaryCard.append(head, kpiGrid, editForm);

    // 2. Consolidation budget & cadence card
    const consCard = create('article', 'veil-card');
    consCard.hidden = true;
    let consLoaded = null;
    let consRevision = null;
    const consHead = create('div', 'veil-card-head');
    const consTitle = create('h3', '', '后台认知巩固 · 当前角色（默认关闭灰度）');
    const consBadge = create('span', 'veil-pill', '默认关闭');
    consHead.append(consTitle, consBadge);
    const consCost = create('p', 'budget-subnote');
    const consCounts = create('p', 'budget-subnote');
    const consForm = create('form', 'filter-bar budget-edit-box');
    const consEnLabel = create('label', 'budget-check', '启用后台巩固 ');
    const consEnInput = document.createElement('input');
    consEnInput.type = 'checkbox';
    consEnLabel.append(consEnInput);
    const consCapLabel = create('label', 'budget-field', '巩固日上限 ¥（0 暂停）');
    const consCapInput = document.createElement('input');
    Object.assign(consCapInput, { type: 'number', min: '0', max: '5', step: 'any', required: true });
    consCapInput.style.width = '92px';
    consCapLabel.append(consCapInput);
    const consIntervalLabel = create('label', 'budget-field', '间隔（小时）');
    const consIntervalInput = document.createElement('input');
    Object.assign(consIntervalInput, { type: 'number', min: '1', max: '168', step: '1', required: true });
    consIntervalInput.style.width = '76px';
    consIntervalLabel.append(consIntervalInput);
    const consMaxLabel = create('label', 'budget-field', '每日最多次数');
    const consMaxInput = document.createElement('input');
    Object.assign(consMaxInput, { type: 'number', min: '1', max: '12', step: '1', required: true });
    consMaxInput.style.width = '76px';
    consMaxLabel.append(consMaxInput);
    const consSave = create('button', 'veil-btn primary sm', '保存巩固预算与频率');
    consSave.type = 'submit';
    const consNote = create('small', 'budget-save-note');
    consNote.setAttribute('role', 'status');
    consForm.append(consEnLabel, consCapLabel, consIntervalLabel, consMaxLabel, consSave, consNote);
    consCard.append(consHead, consCost, consCounts, consForm);

    // 3. Module budget controls + breakdown card
    const catCard = create('article', 'veil-card');
    const catHead = create('div', 'veil-card-head');
    const catTitleWrap = create('div');
    catTitleWrap.append(
      create('h3', '', '各模块预算上限与今日支出明细'),
      create('small', '', '自主活动、瞄一眼、经历整理有独立日上限；其余模块共用上方总预算'),
    );
    catHead.append(catTitleWrap);

    const capForm = create('form', 'filter-bar budget-edit-box');
    const capInputs = {};
    let loadedCaps = {};
    for (const [id, label] of [['autonomy', '自主每日总额度 ¥'], ['daily_max_runs', '每日最多唤醒次数'], ['glance', '瞄一眼每日费用上限 ¥']]) {
      const field = create('label', 'budget-field', label);
      const input = document.createElement('input');
      Object.assign(input, { type: 'number', min: '0', max: '1000', step: 'any', required: true });
      input.style.width = '96px';
      if (id === 'daily_max_runs') Object.assign(input, { min: '1', step: '1' });
      capInputs[id] = input;
      field.append(input);
      capForm.append(field);
    }
    const autonomyNote = create('p', 'budget-subnote');
    const capSave = create('button', 'veil-btn primary sm', '保存分类上限');
    capSave.type = 'submit';
    const capNote = create('small', 'budget-save-note', '');
    capNote.setAttribute('role', 'status');
    capForm.append(capSave, capNote);

    const expForm = create('form', 'filter-bar budget-edit-box');
    const expLabel = create('label', 'budget-field', '经历整理每日费用上限 ¥');
    const expInput = document.createElement('input');
    Object.assign(expInput, { type: 'number', min: '0', max: '1000', step: 'any', required: true });
    expInput.style.width = '96px';
    expLabel.append(expInput);
    const expSave = create('button', 'veil-btn primary sm', '保存经历整理上限');
    expSave.type = 'submit';
    const expNote = create('small', 'budget-save-note');
    expNote.setAttribute('role', 'status');
    expForm.append(expLabel, expSave, expNote);

    const catBody = create('div', 'workspace-content');
    // Keep editable forms grouped above the long settlement & token breakdown list.
    catCard.append(catHead, capForm, autonomyNote, expForm, catBody);

    root.append(summaryCard, consCard, catCard);
    host.replaceChildren(root);

    async function load() {
      refresh.disabled = true;
      status.textContent = '正在读取本机账本…';
      try {
        const response = await request('/api/budget/summary');
        if (!response.ok) throw new Error('budget unavailable');
        const data = await response.json();
        if (data?.schema_version !== 1 || !data.daily || !data.monthly || !Array.isArray(data.categories)) {
          throw new Error('budget payload unavailable');
        }
        status.textContent = data.ledger_unverified
          ? '账本存在待核实记录，付费请求已暂停'
          : '全部角色共用实时账本 · 修改限额后保存即生效并跨重启保留';

        // limit_cny includes today's approved raise; the editable field must show the base limit,
        // otherwise saving an untouched form folds the raise into the base and inflates the cap.
        const dailyBase = formatCnyValue(data.daily.base_limit_cny ?? data.daily.limit_cny);
        const monthlyBase = formatCnyValue(data.monthly.base_limit_cny ?? data.monthly.limit_cny);
        if (dailyBase != null) dailyInput.value = dailyBase;
        if (monthlyBase != null) monthlyInput.value = monthlyBase;

        const raiseVal = Number(data.daily.raise_cny || 0);
        const dailyCapNote = raiseVal > 0
          ? `上限 ${currency(data.daily.limit_cny)}（基础 ${currency(dailyBase)} + 今日临时提额 ${currency(data.daily.raise_cny)}）· 余额 ${currency(data.daily.remaining_cny)}`
          : `上限 ${currency(data.daily.limit_cny)} · 余额 ${currency(data.daily.remaining_cny)}`;

        kpiGrid.replaceChildren();
        for (const [label, spent, limit, subText] of [
          [`今日实际支出 (${data.day})`, data.daily.spent_cny, data.daily.limit_cny, dailyCapNote],
          [`本月实际支出 (${data.month})`, data.monthly.spent_cny, data.monthly.limit_cny, `上限 ${currency(data.monthly.limit_cny)} · 余额 ${currency(data.monthly.remaining_cny)}`],
          ['预留金额（待核对）', data.pending_cny, null, '请求进行中按上限预留，结算后转入实际支出'],
        ]) {
          const card = create('div', 'veil-card');
          card.style.padding = '12px 14px';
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
        if (data.experience_memory) expInput.value = formatCnyValue(data.experience_memory.daily_budget_cny) ?? '1';
        consCard.hidden = !cons;
        if (cons) {
          const capText = formatCnyValue(cons.daily_cap_cny ?? '0.05') ?? '0.05';
          consLoaded = {
            enabled: Boolean(cons.enabled),
            daily_budget_cny: Number(capText),
            interval_hours: Number(cons.interval_hours ?? 24),
            max_runs_per_day: Number(cons.max_runs_per_day ?? 2),
          };
          consRevision = typeof cons.settings_revision === 'number' ? cons.settings_revision : null;
          consEnInput.checked = consLoaded.enabled;
          consCapInput.value = capText;
          consIntervalInput.value = String(cons.interval_hours ?? 24);
          consMaxInput.value = String(cons.max_runs_per_day ?? 2);
          consBadge.textContent = cons.enabled ? '已启用' : '已关闭（灰度）';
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
        capInputs.daily_max_runs.value = activity.daily_max_runs ?? '';
        const nextWake = activity.wake_active ? '本次结束后更新还可醒来的次数和额度。'
          : `今日还可醒来 ${activity.remaining_runs ?? '—'} 次，下一次停止开工具参考金额约 ${currency(activity.next_run_budget_cny)}；可能另有收尾调用，并非精确扣费硬上限。`;
        autonomyNote.textContent = `自然醒和自主闹钟共用每日次数。每天剩余额度 ÷ 剩余次数动态分配给下一次醒来；上次少花的钱留给后面。 ${nextWake} 当前自主最多 ${activity.max_tool_steps ?? '—'} 个工具步骤、${activity.max_runtime_minutes ?? '—'} 分钟；瞄一眼独立最多 ${activity.glance_max_steps ?? '—'} 步。所有请求还共同受全程序日／月额度与预留保护限制。`;
        for (const item of data.categories) {
          if (capInputs[item.id] && item.limit_cny != null) {
            capInputs[item.id].value = formatCnyValue(item.limit_cny) ?? String(item.limit_cny);
          }
        }
        loadedCaps = Object.fromEntries(Object.entries(capInputs).map(([key, input]) => [key, String(input.value)]));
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
        const modelSummaryLine = create('p', 'budget-subnote', data.model_summary || '今日暂无已结算模型请求。');
        catBody.append(create('h4', '', '今日已结算模型'), modelSummaryLine);

        const breakdown = Array.isArray(data.breakdown) ? data.breakdown : [];
        const bdHead = create('h4', '', '模块 × 模型 × Token 明细');
        catBody.append(bdHead);
        if (!breakdown.length) {
          catBody.append(create('p', '', '账本暂无可汇总的模块与 Token 明细。'));
        } else {
          const filterRow = create('div', 'filter-bar');
          const dateSelect = create('select', 'veil-input');
          dateSelect.setAttribute('aria-label', '筛选日期');
          const catSelect = create('select', 'veil-input');
          catSelect.setAttribute('aria-label', '筛选模块');
          const modelSelect = create('select', 'veil-input');
          modelSelect.setAttribute('aria-label', '筛选模型');

          const addOpt = (sel, val, lbl) => {
            const opt = create('option', '', lbl);
            opt.value = val;
            sel.append(opt);
          };
          const dates = [...new Set(breakdown.map(r => r.date).filter(Boolean))];
          const cats = [...new Set(breakdown.map(r => r.category).filter(Boolean))];
          const modelNames = [...new Set(breakdown.map(r => r.model).filter(Boolean))];

          addOpt(dateSelect, '', '全部日期（近 30 天）');
          for (const d of dates) addOpt(dateSelect, d, d === data.day ? `${d}（今天）` : d);
          if (dates.includes(data.day)) dateSelect.value = data.day;

          addOpt(catSelect, '', '全部模块');
          for (const c of cats) addOpt(catSelect, c, categoryNames[c] || c);

          addOpt(modelSelect, '', '全部模型');
          for (const m of modelNames) addOpt(modelSelect, m, m);

          filterRow.append(dateSelect, catSelect, modelSelect);
          const bdSummary = create('small', 'budget-subnote', '');
          const bdList = create('div', 'layer-list');
          catBody.append(filterRow, bdSummary, bdList);

          const renderBreakdown = () => {
            const dVal = dateSelect.value;
            const cVal = catSelect.value;
            const mVal = modelSelect.value;
            const filtered = breakdown.filter(r =>
              (!dVal || r.date === dVal) && (!cVal || r.category === cVal) && (!mVal || r.model === mVal));
            let totalCalls = 0;
            let totalPrompt = 0;
            let totalComp = 0;
            let totalCached = 0;
            let totalCacheUnknown = 0;
            let totalEstCalls = 0;
            for (const r of filtered) {
              totalCalls += Number(r.calls || 0);
              totalPrompt += Number(r.prompt_tokens || 0);
              totalComp += Number(r.completion_tokens || 0);
              totalCached += Number(r.cached_tokens || 0);
              totalCacheUnknown += Number(r.cache_unknown_calls || 0);
              totalEstCalls += Number(r.estimated_calls || 0);
            }
            bdSummary.textContent = `匹配 ${filtered.length} 组 · 已结算 ${totalCalls} 次 · 输入 ${totalPrompt.toLocaleString()} / 输出 ${totalComp.toLocaleString()} tokens · 已报告缓存 ${totalCached.toLocaleString()} tokens`
              + (totalCacheUnknown ? `（另有 ${totalCacheUnknown} 次未报告缓存/未知）` : '')
              + (totalEstCalls ? ` · 含估算/恢复 ${totalEstCalls} 次` : '');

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
                create('strong', '', `${r.date} · ${modLabel} · ${r.model}`),
                create('span', 'veil-pill', `${currency(r.spent_cny)}（${r.calls || 0} 次）`)
              );
              const cacheText = Number(r.cache_reported_calls || 0) > 0
                ? `缓存 ${Number(r.cached_tokens || 0).toLocaleString()} tokens（${r.cache_reported_calls} 次已报告${r.cache_unknown_calls ? `，${r.cache_unknown_calls} 次未知` : ''}）`
                : (Number(r.cache_unknown_calls || 0) > 0 ? `缓存未知（${r.cache_unknown_calls} 次未报告）` : '缓存 0/未知');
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

          dateSelect.addEventListener('change', renderBreakdown);
          catSelect.addEventListener('change', renderBreakdown);
          modelSelect.addEventListener('change', renderBreakdown);
          renderBreakdown();
        }
      } catch {
        status.textContent = '暂时无法读取预算账本，请检查本机连接后重试。';
      } finally {
        refresh.disabled = false;
      }
    }

    editForm.addEventListener('submit', async event => {
      event.preventDefault();
      saveBtn.disabled = true;
      saveNote.textContent = '正在保存…';
      try {
        const res = await request('/api/models', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ limits: { daily_cny: dailyInput.value, monthly_cny: monthlyInput.value } }),
        });
        const payload = await res.json().catch(() => null);
        if (!res.ok) throw new Error(payload?.message || payload?.error || '保存失败');
        const domDaily = document.getElementById('limit-daily');
        const domMonthly = document.getElementById('limit-monthly');
        if (domDaily) domDaily.value = dailyInput.value;
        if (domMonthly) domMonthly.value = monthlyInput.value;
        if (payload?.models && typeof window?.syncModelsView === 'function') {
          window.syncModelsView(payload.models);
        }
        saveNote.textContent = '预算上限已保存，重启后保留';
        await load();
      } catch (err) {
        saveNote.textContent = err.message || '保存失败';
      } finally {
        saveBtn.disabled = false;
      }
    });

    capForm.addEventListener('submit', async event => {
      event.preventDefault();
      const limits = Object.fromEntries(Object.entries(capInputs)
        .filter(([key, input]) => input.value !== '' && String(input.value) !== (loadedCaps[key] ?? ''))
        .map(([key, input]) => [key, input.value]));
      if (!Object.keys(limits).length) {
        capNote.textContent = '额度未改动。';
        return;
      }
      capSave.disabled = true;
      capNote.textContent = '正在保存…';
      try {
        const res = await request('/api/budget/category', {
          method: 'POST', headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ limits }),
        });
        const payload = await res.json().catch(() => null);
        if (!res.ok) throw Error(payload?.error || '保存失败');
        capNote.textContent = '分类上限已保存。本次活动的参考额度不重算。';
        await load();
      } catch (error) { capNote.textContent = error.message || '保存失败'; }
      finally { capSave.disabled = false; }
    });

    expForm.addEventListener('submit', async event => {
      event.preventDefault();
      expSave.disabled = true;
      expNote.textContent = '正在保存…';
      try {
        const res = await request('/api/experience-memory', {
          method: 'POST', headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ daily_budget_cny: expInput.value }),
        });
        const payload = await res.json().catch(() => null);
        if (!res.ok) throw Error(payload?.error || '保存失败');
        expNote.textContent = '经历整理上限已保存，即时生效并持久化。';
        await load();
      } catch (error) { expNote.textContent = error.message || '保存失败'; }
      finally { expSave.disabled = false; }
    });

    consForm.addEventListener('submit', async event => {
      event.preventDefault();
      const next = {
        enabled: Boolean(consEnInput.checked),
        daily_budget_cny: Number(consCapInput.value),
        interval_hours: Number(consIntervalInput.value),
        max_runs_per_day: Number(consMaxInput.value),
      };
      const changed = {};
      for (const [k, v] of Object.entries(next)) {
        if (!consLoaded || consLoaded[k] !== v) changed[k] = v;
      }
      if (!Object.keys(changed).length) {
        consNote.textContent = '配置未改动。';
        return;
      }
      consSave.disabled = true;
      consNote.textContent = '正在保存…';
      try {
        const body = { values: changed };
        if (consRevision !== null) body.expected_revision = consRevision;
        const res = await request('/api/brain/consolidation/settings', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify(body),
        });
        const payload = await res.json().catch(() => null);
        if (!res.ok || !payload?.ok) {
          if (res.status === 409) await load();
          throw new Error(payload?.error || '保存失败');
        }
        consNote.textContent = '已保存并持久化，下次巩固周期生效，无需重启。';
        await load();
      } catch (err) {
        consNote.textContent = err.message || '保存失败';
      } finally {
        consSave.disabled = false;
      }
    });

    refresh.addEventListener('click', load);
    return load();
  };
})();
