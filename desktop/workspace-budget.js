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
  const currency = value => (value == null ? '—' : `¥${value}`);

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
    const root = create('div', 'workspace-content');

    // Summary & editable controls header card
    const summaryCard = create('article', 'veil-card');
    const head = create('div', 'veil-card-head');
    const titleWrap = create('div');
    const title = create('h3', '', '预算账本与消费上限');
    const status = create('small', '', '正在读取本机账本…');
    status.setAttribute('role', 'status');
    titleWrap.append(title, status);
    const refresh = create('button', 'veil-btn sm', '刷新数据');
    refresh.type = 'button';
    head.append(titleWrap, refresh);

    const kpiGrid = create('div', 'kpi-grid');
    kpiGrid.style.marginBottom = '14px';

    const editForm = create('form', 'filter-bar');
    editForm.style.padding = '12px 14px';
    editForm.style.borderRadius = '12px';
    editForm.style.background = 'var(--surface-muted)';
    editForm.style.border = '1px solid var(--veil-rule)';

    const dailyLbl = create('label', '', '每日消费上限 ¥');
    const dailyInput = document.createElement('input');
    dailyInput.type = 'number';
    dailyInput.min = '0.01';
    dailyInput.max = '1000';
    dailyInput.step = 'any';
    dailyInput.style.width = '96px';
    dailyLbl.append(dailyInput);

    const monthlyLbl = create('label', '', '每月消费上限 ¥');
    const monthlyInput = document.createElement('input');
    monthlyInput.type = 'number';
    monthlyInput.min = '0.01';
    monthlyInput.max = '30000';
    monthlyInput.step = 'any';
    monthlyInput.style.width = '110px';
    monthlyLbl.append(monthlyInput);

    const saveBtn = create('button', 'veil-btn primary sm workspace-budget-save', '保存预算上限');
    saveBtn.type = 'submit';
    const saveNote = create('small', '', '');
    editForm.append(dailyLbl, monthlyLbl, saveBtn, saveNote);
    summaryCard.append(head, kpiGrid, editForm);

    // Categories & model usage card
    const catCard = create('article', 'veil-card');
    const catHead = create('div', 'veil-card-head');
    catHead.append(create('h3', '', '今日分项结算与模型明细'));
    const catBody = create('div', 'workspace-content');
    const capForm = create('form', 'filter-bar');
    const capInputs = {};
    for (const [id, label] of [['autonomy', '自主活动每日费用上限 ¥'], ['glance', '瞄一眼每日费用上限 ¥']]) {
      const field = create('label', '', label);
      const input = document.createElement('input');
      Object.assign(input, { type: 'number', min: '0', max: '1000', step: '0.01', required: true });
      capInputs[id] = input;
      field.append(input);
      capForm.append(field);
    }
    const capSave = create('button', 'veil-btn primary sm', '保存分类上限');
    capSave.type = 'submit';
    const capNote = create('small', '', '');
    capNote.setAttribute('role', 'status');
    capForm.append(capSave, capNote);
    catCard.append(catHead, capForm, catBody);

    const expForm = create('form', 'filter-bar');
    const expLabel = create('label', '', '经历整理每日费用上限 ¥');
    const expInput = document.createElement('input');
    Object.assign(expInput, { type: 'number', min: '0', max: '1000', step: '0.01', required: true });
    expLabel.append(expInput);
    const expSave = create('button', 'veil-btn primary sm', '保存经历整理上限');
    expSave.type = 'submit';
    const expNote = create('small');
    expNote.setAttribute('role', 'status');
    expForm.append(expLabel, expSave, expNote);
    catCard.append(expForm);

    const consCard = create('article', 'veil-card');
    consCard.hidden = true;
    let consLoaded = null;
    let consRevision = null;
    const consTitle = create('h3', '', '后台认知巩固 · 当前角色（默认关闭灰度）');
    const consCost = create('p');
    const consCounts = create('p');
    const consForm = create('form', 'filter-bar');
    const consEnLabel = create('label', '', '启用后台巩固 ');
    const consEnInput = document.createElement('input');
    consEnInput.type = 'checkbox';
    consEnLabel.append(consEnInput);
    const consCapLabel = create('label', '', '巩固日上限 ¥（0 暂停）');
    const consCapInput = document.createElement('input');
    Object.assign(consCapInput, { type: 'number', min: '0', max: '5', step: '0.01', required: true });
    consCapLabel.append(consCapInput);
    const consIntervalLabel = create('label', '', '间隔（小时）');
    const consIntervalInput = document.createElement('input');
    Object.assign(consIntervalInput, { type: 'number', min: '1', max: '168', step: '1', required: true });
    consIntervalLabel.append(consIntervalInput);
    const consMaxLabel = create('label', '', '每日最多次数');
    const consMaxInput = document.createElement('input');
    Object.assign(consMaxInput, { type: 'number', min: '1', max: '12', step: '1', required: true });
    consMaxLabel.append(consMaxInput);
    const consSave = create('button', 'veil-btn primary sm', '保存巩固预算与频率');
    consSave.type = 'submit';
    const consNote = create('small');
    consNote.setAttribute('role', 'status');
    consForm.append(consEnLabel, consCapLabel, consIntervalLabel, consMaxLabel, consSave, consNote);
    consCard.append(consTitle, consCost, consCounts, consForm);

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
          : '全部角色共用实时账本 · 修改限额后即时生效';

        // limit_cny includes today's approved raise; the editable field must show the base limit,
        // otherwise saving an untouched form folds the raise into the base and inflates the cap.
        const dailyBase = data.daily.base_limit_cny ?? data.daily.limit_cny;
        const monthlyBase = data.monthly.base_limit_cny ?? data.monthly.limit_cny;
        if (dailyBase != null) dailyInput.value = String(dailyBase);
        if (monthlyBase != null) monthlyInput.value = String(monthlyBase);

        kpiGrid.replaceChildren();
        for (const [label, spent, limit, rem] of [
          [`今日结算 (${data.day})`, data.daily.spent_cny, data.daily.limit_cny, data.daily.remaining_cny],
          [`本月结算 (${data.month})`, data.monthly.spent_cny, data.monthly.limit_cny, data.monthly.remaining_cny],
          ['待核对预留', data.pending_cny, null, null],
        ]) {
          const card = create('div', 'veil-card');
          card.style.padding = '12px 14px';
          card.append(
            create('div', 'kpi-top', label),
            create('div', 'kpi-val', currency(spent)),
            create('div', 'kpi-sub', limit != null ? `上限 ${currency(limit)} · 余额 ${currency(rem)}` : '跨日自动结算'),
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
        if (data.experience_memory) expInput.value = data.experience_memory.daily_budget_cny;
        consCard.hidden = !cons;
        if (cons) {
          consLoaded = {
            enabled: Boolean(cons.enabled),
            daily_budget_cny: Number(cons.daily_cap_cny ?? 0.05),
            interval_hours: Number(cons.interval_hours ?? 24),
            max_runs_per_day: Number(cons.max_runs_per_day ?? 2),
          };
          consRevision = typeof cons.settings_revision === 'number' ? cons.settings_revision : null;
          consEnInput.checked = consLoaded.enabled;
          consCapInput.value = String(cons.daily_cap_cny ?? '0.05');
          consIntervalInput.value = String(cons.interval_hours ?? 24);
          consMaxInput.value = String(cons.max_runs_per_day ?? 2);
          consCost.textContent = '今日已用 ' + currency(cons.spent_cny)
            + ' · 预留 ' + currency(cons.pending_cny) + ' · 额度余额 '
            + currency(cons.remaining_cny) + ' · ' + (cons.status_text || (cons.enabled ? '已启用' : '已关闭'));
          consCounts.textContent = '今日运行 ' + (cons.runs_today ?? 0) + '/' + (cons.max_runs_per_day ?? 2)
            + ' 次 · 累计认知新增 ' + (cons.cognition_written ?? 0)
            + ' / 修订 ' + (cons.cognition_revised ?? 0);
        }

        catBody.replaceChildren();
        for (const item of data.categories) if (capInputs[item.id] && item.limit_cny != null) capInputs[item.id].value = item.limit_cny;
        const grid = create('div', 'layer-list');
        if (data.categories.length) {
          for (const item of data.categories) {
            const box = create('div', 'layer-item');
            const top = create('div', 'layer-item-top');
            top.append(create('strong', '', categoryNames[item.id] || item.id), create('span', 'veil-pill', currency(item.spent_cny)));
            const sub = item.limit_cny != null
              ? `预留 ${currency(item.pending_cny)} · 分类日上限 ${currency(item.limit_cny)}`
              : `预留 ${currency(item.pending_cny)}`;
            box.append(top, create('small', '', sub));
            grid.append(box);
          }
          catBody.append(grid);
        } else {
          catBody.append(create('p', '', '今日暂无分类结算明细，全部消费以总账本为准。'));
        }
        catBody.append(create('h4', '', '今日已结算模型'), create('p', '', data.model_summary || '今日暂无已结算模型请求。'));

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
          const bdSummary = create('small', '', '');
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
                parts.push(`待核对预留 ${r.pending_calls} 笔 ${currency(r.pending_cny)}`);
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
        if (!res.ok) throw new Error('保存失败');
        const domDaily = document.getElementById('limit-daily');
        const domMonthly = document.getElementById('limit-monthly');
        if (domDaily) domDaily.value = dailyInput.value;
        if (domMonthly) domMonthly.value = monthlyInput.value;
        saveNote.textContent = '预算上限已保存';
        await load();
      } catch (err) {
        saveNote.textContent = err.message || '保存失败';
      } finally {
        saveBtn.disabled = false;
      }
    });

    capForm.addEventListener('submit', async event => {
      event.preventDefault();
      capSave.disabled = true;
      capNote.textContent = '正在保存…';
      try {
        const res = await request('/api/budget/category', {
          method: 'POST', headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ limits: { autonomy: capInputs.autonomy.value, glance: capInputs.glance.value } }),
        });
        const payload = await res.json().catch(() => null);
        if (!res.ok) throw Error(payload?.error || '保存失败');
        capNote.textContent = '分类上限已保存，下一次活动起生效。';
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
        expNote.textContent = '经历整理上限已保存，即时生效。';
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
