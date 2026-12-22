(() => {
  'use strict';

  const CUSTOM_PAGES = new Set([
    'brain-home',
    'workspace-events',
    'brain-cognition',
    'brain-recall',
    'brain-health',
    'workspace-budget',
  ]);

  const BRAIN_TABS = [
    { page: 'brain-home', label: '记忆监控', dotId: 'subnav-health-dot' },
    { page: 'memory', label: '记忆档案' },
    { page: 'workspace-events', label: '事件故事' },
    { page: 'brain-health', label: '记忆健康' },
    { page: 'brain-cognition', label: '关系与成长' },
    { page: 'brain-recall', label: '召回与注入' },
  ];

  const CONFIG_TABS = [
    { page: 'more', label: '运行与外观' },
    { page: 'instructions', label: '指令与角色' },
    { page: 'context', label: '实时上下文' },
    { page: 'diagnostics', label: '系统诊断' },
  ];

  const PAGE_META = {
    chat: { crumb: '日常 · 对话', title: '聊天对话' },
    life: { crumb: '日常 · 记录', title: '生活记录与日历' },
    together: { crumb: '日常 · 一起的日子', title: '一起的日子' },
    activity: { crumb: '日常 · 节律', title: '自主活动与伴随' },
    'brain-home': { crumb: 'VEIL Brain · 概览', title: '记忆系统总览' },
    memory: { crumb: 'VEIL Brain · 记忆库', title: '统一记忆库' },
    'workspace-events': { crumb: 'VEIL Brain · 事件故事', title: '共同经历与时间线' },
    'brain-cognition': { crumb: 'VEIL Brain · 关系与认知', title: '关系底座与习得认知' },
    'brain-recall': { crumb: 'VEIL Brain · 召回诊断', title: '记忆检索与注入链路' },
    'brain-health': { crumb: 'VEIL Brain · 健康中心', title: '只读记忆健康检查' },
    peter: { crumb: 'VEIL Brain · 角色档案', get title(){return characterName()+' 角色与关系页'} },
    mcp: { crumb: '管理 · 工具接入', title: 'MCP 与工具权限' },
    context: { crumb: '管理 · 统一配置', title: '上下文层与共享文件' },
    instructions: { crumb: '管理 · 统一配置', title: '系统指令与角色准则' },
    more: { crumb: '管理 · 统一配置', title: '模型、外观与系统设置' },
    diagnostics: { crumb: '管理 · 诊断证据', title: '原始请求快照与追踪' },
    'workspace-budget': { crumb: '管理 · 账本预算', title: '实时费用与分类预算' },
  };

  const customSections = new Map();
  let jumpRoot = null;
  let jumpUp = null;
  let jumpDown = null;
  let indicatorRaf = 0;

  const el = veilElement;

  let helpCount = 0;
  window.veilSettingHelp = (label, ...lines) => {
    const wrap = el('div', 'setting-help');
    const button = el('button', 'setting-help-button');
    const icon = el('span');
    icon.dataset.lucide = 'info'; icon.dataset.size = '16';
    button.append(icon);
    window.veilIconify(button);
    const panel = el('div', 'setting-help-panel');
    panel.id = 'setting-help-live-' + (++helpCount);
    panel.setAttribute('popover', 'auto');
    button.type = 'button';
    button.setAttribute('aria-label', label + '的说明');
    button.setAttribute('popovertarget', panel.id);
    panel.append(...lines.filter(Boolean).map(line => el('p', '', line)));
    wrap.append(button, panel);
    return wrap;
  };

  window.veilSettingTitle = (label, ...notes) => {
    const title = el('div', 'settings-title');
    if (notes.some(Boolean)) title.append(window.veilSettingHelp(label, ...notes));
    title.append(el('strong', '', label));
    return title;
  };

  document.addEventListener('beforetoggle', event => {
    const panel = event.target;
    if (event.newState !== 'open' || !panel.matches?.('.setting-help-panel')) return;
    const icon = panel.previousElementSibling.getBoundingClientRect();
    const width = document.documentElement.clientWidth;
    const height = document.documentElement.clientHeight;
    const below = height - icon.bottom - 10;
    const above = icon.top - 10;
    const flip = below < 150 && above > below;
    panel.style.left = Math.max(12, Math.min(icon.left, width - Math.min(270, width - 24) - 12)) + 'px';
    panel.style.top = flip ? 'auto' : (icon.bottom + 4) + 'px';
    panel.style.bottom = flip ? (height - icon.top + 4) + 'px' : 'auto';
    panel.style.maxHeight = (flip ? above : below) + 'px';
  }, true);
  document.addEventListener('scroll', event => {
    const panel = document.querySelector('.setting-help-panel:popover-open');
    if (panel && event.target !== panel) panel.hidePopover();
  }, true);

  function applyVisualThemeState(visualTheme, broadcastToMain = false) {
    const themeId = ['rose', 'gold', 'blue', 'night'].includes(visualTheme) ? visualTheme : 'rose';
    const root = document.documentElement;
    root.dataset.visualTheme = themeId;
    root.dataset.theme = themeId === 'night' ? 'dark' : 'light';
    for (const btn of document.querySelectorAll('[data-visual-theme-pick]')) {
      btn.setAttribute('aria-pressed', String(btn.dataset.visualThemePick === themeId));
    }
    if (broadcastToMain && window.veilDesktop?.saveTheme) {
      window.veilDesktop.saveTheme(themeId).catch(() => {});
    }
  }

  function initThemePills() {
    for (const btn of document.querySelectorAll('[data-visual-theme-pick]')) {
      btn.addEventListener('click', () => {
        applyVisualThemeState(btn.dataset.visualThemePick, true);
      });
    }
    window.veilDesktop?.getVisualTheme?.().then(res => {
      if (res?.visualTheme) applyVisualThemeState(res.visualTheme, false);
      else if (document.documentElement.dataset.theme === 'dark') applyVisualThemeState('night', false);
      else applyVisualThemeState('rose', false);
    }).catch(() => {});
    window.veilDesktop?.onThemeChanged?.(payload => {
      if (payload?.visualTheme) applyVisualThemeState(payload.visualTheme, false);
      else if (payload?.theme) applyVisualThemeState(payload.theme === 'dark' ? 'night' : 'rose', false);
    });
  }

  function subnavTabsFor(page) {
    if (BRAIN_TABS.some(t => t.page === page)) return BRAIN_TABS;
    if (CONFIG_TABS.some(t => t.page === page)) return CONFIG_TABS;
    return null;
  }

  function positionIndicator(track, indicator, activeTab) {
    if (!track || !indicator || !activeTab) {
      if (indicator) indicator.style.opacity = '0';
      return;
    }
    cancelAnimationFrame(indicatorRaf);
    indicatorRaf = requestAnimationFrame(() => {
      const tr = track.getBoundingClientRect();
      const ar = activeTab.getBoundingClientRect();
      if (!ar.width) {
        indicator.style.opacity = '0';
        return;
      }
      indicator.style.opacity = '1';
      indicator.style.width = `${Math.round(ar.width)}px`;
      indicator.style.transform = `translateX(${Math.round(ar.left - tr.left - 4)}px)`;
    });
  }

  function updateSubnav(page) {
    const shell = document.getElementById('subnav-shell');
    const track = document.getElementById('subnav-track');
    const indicator = document.getElementById('subnav-indicator');
    const crumb = document.getElementById('topbar-crumb');
    const meta = PAGE_META[page] || { crumb: 'VEIL', title: page };
    if (crumb) crumb.textContent = meta.crumb;
    if (!shell || !track) return;
    const tabs = subnavTabsFor(page);
    if (!tabs || document.body.classList.contains('detached-window')) {
      shell.hidden = true;
      return;
    }
    shell.hidden = false;
    track.querySelectorAll('.subnav-tab').forEach(node => node.remove());
    let activeNode = null;
    for (const tab of tabs) {
      const btn = el('button', 'subnav-tab', tab.label);
      btn.type = 'button';
      btn.dataset.subnavPage = tab.page;
      const selected = tab.page === page;
      btn.setAttribute('aria-selected', String(selected));
      if (tab.dotId) {
        const dot = el('span', 'subnav-dot');
        dot.id = tab.dotId;
        dot.hidden = !window.veilBrain?.hasHealthWarnings?.();
        btn.append(dot);
      }
      btn.addEventListener('click', () => go(tab.page));
      track.append(btn);
      if (selected) activeNode = btn;
    }
    positionIndicator(track, indicator, activeNode);
  }

  function ensureCustomSection(page) {
    if (customSections.has(page)) return customSections.get(page);
    const parent = document.getElementById('log')?.parentElement || document.querySelector('.workspace') || document.body;
    const section = el('section', 'page workspace-view');
    section.id = `${page}-view`;
    section.dataset.pageView = page;
    section.hidden = true;
    const meta = PAGE_META[page] || { crumb: 'VEIL', title: page };
    const head = el('div', 'workspace-heading');
    head.append(el('p', 'workspace-kicker', meta.crumb), el('h2', '', meta.title));
    const host = el('div', 'workspace-content');
    section.append(head, host);
    parent.append(section);
    customSections.set(page, { section, host });
    return customSections.get(page);
  }

  async function renderCustomPage(page) {
    const { host } = customSections.get(page);
    if (window.veilBrain?.isBrainPage?.(page)) {
      await window.veilBrain.renderPage(page, host, window.workspaceRequest);
      return;
    }
    if (page === 'workspace-budget' && typeof window.renderWorkspaceBudget === 'function') {
      await window.renderWorkspaceBudget(host, window.workspaceRequest);
    }
  }

  function ensureJumpButtons() {
    if (jumpRoot) return;
    jumpRoot = el('div', 'workspace-jump');
    jumpRoot.hidden = true;
    jumpUp = el('button', '', '↑');
    jumpUp.type = 'button';
    jumpUp.hidden = true;
    jumpUp.setAttribute('aria-label', '回到顶部');
    jumpDown = el('button', '', '↓');
    jumpDown.type = 'button';
    jumpDown.hidden = true;
    jumpDown.setAttribute('aria-label', '回到底部');
    jumpRoot.append(jumpUp, jumpDown);
    document.body.append(jumpRoot);

    const activeScroller = () => {
      const page = document.body.dataset.currentPage;
      if (page === 'chat') return document.getElementById('log');
      if (CUSTOM_PAGES.has(page)) return customSections.get(page)?.section || null;
      return [...document.querySelectorAll('.page:not(.workspace-view)')].find(p => !p.hidden) || null;
    };
    const updateJump = () => {
      const page = document.body.dataset.currentPage;
      const box = activeScroller();
      if (!box) {
        jumpRoot.hidden = true;
        return;
      }
      const overflow = box.scrollHeight - box.clientHeight > 120;
      const distBottom = box.scrollHeight - box.scrollTop - box.clientHeight;
      if (page === 'chat') {
        jumpRoot.hidden = distBottom <= 140;
        jumpRoot.classList.add('workspace-chat-jump');
        jumpUp.hidden = true;
        jumpDown.hidden = distBottom <= 140;
        return;
      }
      jumpRoot.hidden = !overflow;
      jumpRoot.classList.remove('workspace-chat-jump');
      jumpUp.hidden = box.scrollTop <= 36;
      jumpDown.hidden = distBottom <= 36;
    };
    jumpUp.addEventListener('click', () => {
      const box = activeScroller();
      if (box) box.scrollTo({ top: 0, behavior: 'smooth' });
    });
    jumpDown.addEventListener('click', () => {
      const box = activeScroller();
      if (box) box.scrollTo({ top: box.scrollHeight, behavior: 'smooth' });
    });
    document.addEventListener('scroll', updateJump, true);
    window.addEventListener('resize', () => {
      updateJump();
      updateSubnav(document.body.dataset.currentPage);
    });
    window.__veilUpdateJump = updateJump;
  }

  const pairedPages = ['memory', 'workspace-events'];
  const pageButtons = [...document.querySelectorAll('[data-page], [data-workspace-page], [data-rail-page], [data-setting-page]')];
  const buttonPage = ({dataset}) => dataset.page || dataset.workspacePage || dataset.railPage || dataset.settingPage;

  async function go(page, target, received = false) {
    if (!Object.hasOwn(PAGE_META, page)) return false;
    const sharedReader = pairedPages.includes(detachedView) && pairedPages.includes(page);
    const otherWindow = page !== detachedView && !sharedReader;
    if (!received && otherWindow && (detachedView || detachedViews.has(page))) {
      try {
        if (await window.veilDesktop.focusView(page, target)) return true;
      } catch { /* a failed route must be visible */ }
      window.notify?.('无法打开目标页面', 'error');
      return false;
    }
    if (detachedView && otherWindow) return false;
    const previous = document.body.dataset.currentPage, previousContext = dashboardContext();
    if (previous === 'peter' && page !== 'peter' && await window.peterLeaveGuard?.() === 'cancel') return false;
    if (previous && previous !== page) window.veilBrain?.leavePage?.(previous);
    if (CUSTOM_PAGES.has(page)) ensureCustomSection(page);
    document.body.dataset.currentPage = page;
    for (const view of document.querySelectorAll('[data-page-view]')) view.hidden = view.dataset.pageView !== page;
    for (const button of pageButtons) {
      const active = buttonPage(button) === page;
      if (button.dataset.workspacePage) button.setAttribute('aria-current', String(active));
      if (button.dataset.page) {
        button.classList.toggle('active', active);
        if (active) button.setAttribute('aria-current', 'page');
        else button.removeAttribute('aria-current');
      }
    }
    window.veilMobile?.closeApps?.();
    if (page !== 'activity') {
      updateSubnav(page);
      window.__veilUpdateJump?.();
    }
    if (previousContext !== dashboardContext() || (page === 'activity' && page !== previous)) refreshDashboard();
    if (CUSTOM_PAGES.has(page)) void renderCustomPage(page);
    if (page === 'more' && !window.veilMobile) {
      void loadWindowsApps();
      $('config-overview-refresh').click();
    }
    if (page === 'context' || page === 'instructions') {
      const pane = $('instructions-pane-snapshots');
      $(page === 'context' ? 'context-snapshots' : 'instructions-view').append(pane);
      if (page === 'instructions') await inspection.openInstructions();
      else {
        pane.hidden = false;
        inspection.loadSnapshots(true);
      }
    }
    if (page === 'diagnostics') window.diagnosticsLoad?.();
    if (page === 'memory' && !target) window.veilBrain.mountMemoryLibraryAddon(window.workspaceRequest);
    if (page === 'peter') window.peterLoadPage?.();
    if (page === 'life' && !target) window.loadLife?.();
    if (page === 'together') window.veilChatArchive.loadTogether();
    if (page === 'mcp') loadMCP();
    const open = { memory: 'openMemory', 'workspace-events': 'openEvent', 'brain-recall': 'openRecallTurn' }[page];
    if (target && open) window.veilBrain?.[open]?.(target);
    if (target && page === 'instructions') window.veilOpenSnapshot?.(target);
    return true;
  }

  window.veilWorkspace = {
    go,
    refreshSubnav: () => updateSubnav(document.body.dataset.currentPage),
    applyVisualTheme: applyVisualThemeState,
    openMemory: id => go('memory', id),
    openEvent: id => go('workspace-events', id),
    openRecallTurn: id => go('brain-recall', id),
  };

  let loadMCP;
  function bindServices() {
    let mcpView={enabled:false,services:[]},mcpEditing=null,mcpLoading=false,mcpReady=false,mcpSaving=false,mcpSaveQueue=Promise.resolve(),mcpGeneration=0,mcpSignature='',mcpActionError='';
    $('mcp-add').disabled=true;$('mcp-enabled').disabled=true;
    function mcpConfig(source=mcpView){
      return {enabled:source.enabled,services:source.services.map(({id,builtin,adapter,managed,direct_grant,command,args,cwd,enabled,permission})=>builtin?{id,builtin:true,adapter,enabled}:{id,managed,direct_grant,command,args,cwd,enabled,permission})}
    }
    async function loadMCP(force=false){
      if(mcpLoading||mcpSaving||document.hidden)return;
      const generation=mcpGeneration;
      mcpLoading=true;if(!mcpReady||force)$('mcp-status').textContent='读取服务状态中…';
      try{
        const response=await api(force?'/api/mcp?retry=1':'/api/mcp');const data=await response.json();
        if(generation!==mcpGeneration)return;
        if(!response.ok)throw new Error(data.error||'读取失败');
        const signature=JSON.stringify(data);
        mcpReady=true;if(force)mcpActionError='';
        if(signature!==mcpSignature){mcpView=data;mcpSignature=signature;renderMCP()}
        else $('mcp-status').textContent=mcpActionError||mcpView.error||`${mcpView.services.length} 个服务`;
      }
      catch(error){if(generation===mcpGeneration)$('mcp-status').textContent=(!mcpReady||force)?error.message:'上次刷新失败，显示的是旧状态'}
      finally{mcpLoading=false}
    }
    function saveMCP(change){
      const task=mcpSaveQueue.then(()=>saveMCPNow(change));mcpSaveQueue=task.catch(()=>{});return task;
    }
    async function saveMCPNow(change){
      if(!mcpReady){$('mcp-status').textContent='等配置读完';return false}
      mcpSaving=true;mcpGeneration++;
      $('mcp-status').textContent='正在保存…';
      try{
        for(let attempt=0;attempt<3;attempt++){
          const currentResponse=await api('/api/mcp');const current=await currentResponse.json();
          if(!currentResponse.ok)throw new Error(current.error||'读取失败');
          const next=change(mcpConfig(current));
          const response=await api('/api/mcp',{...next,revision:current.revision},30000);const data=await response.json();
          if(response.status===409)continue;
          if(!response.ok)throw new Error(data.error||'保存失败');
          mcpView=data;mcpSignature=JSON.stringify(data);mcpActionError='';renderMCP();return true;
        }
        throw new Error('别处正在改配置');
      }
      catch(error){mcpActionError=error.message;$('mcp-status').textContent=error.message;return false}
      finally{mcpSaving=false;mcpGeneration++}
    }
    function renderMCP(){
      $('mcp-add').hidden=Boolean(window.veilMobile);
      $('mcp-add').disabled=!mcpReady;$('mcp-enabled').disabled=!mcpReady;
      $('mcp-enabled').checked=mcpView.enabled;
      $('mcp-status').textContent=mcpActionError||mcpView.error||`${mcpView.services.length} 个服务`;
      const list=$('mcp-list');
      const openIds=new Set([...list.querySelectorAll('details[open]')].map(node=>node.dataset.service));
      const focusKey=list.contains(document.activeElement)?document.activeElement.dataset.mcpFocus:null;
      let restoreFocus;
      list.replaceChildren();
      if(!mcpView.services.length){const p=document.createElement('p');p.className='muted';p.textContent='还没有 MCP 服务';list.append(p)}
      for(const service of mcpView.services){
        const card=document.createElement('article');card.className='surface mcp-card';
        const heading=document.createElement('div');heading.className='mcp-service-row';
        const title=document.createElement('h3');title.textContent=service.id;
        const status=document.createElement('span');status.className='state-pill';status.dataset.status=service.status;
        status.textContent=service.status==='error'?'连接失败':service.status==='connecting'?'连接中':service.status==='connected'?(service.builtin?'已启用':'已连接'):service.enabled&&!mcpView.enabled?'总开关关闭':'已停用';
        const travel=service.managed==='nowhere';
        const tools=Array.isArray(service.tools)?service.tools:[];
        const switchLabel=document.createElement('label');switchLabel.className='mcp-switch';
        const toggle=document.createElement('input');toggle.type='checkbox';toggle.setAttribute('role','switch');toggle.checked=service.enabled;
        toggle.setAttribute('aria-label',travel?`${service.id}（启用需直接调用授权，停用即撤销）`:`${service.id} 服务`);
        toggle.dataset.mcpFocus=`switch:${service.id}`;
        if(focusKey===toggle.dataset.mcpFocus)restoreFocus=toggle;
        const track=document.createElement('span');track.className='mcp-switch-track';track.setAttribute('aria-hidden','true');
        switchLabel.append(toggle,track);heading.append(title,status,switchLabel);card.append(heading);
        toggle.onchange=async()=>{
          const enabled=toggle.checked;
          if(travel&&enabled&&!window.veilMobile&&!confirm(('让 '+characterName()+' 直接调用乌有乡工具，改他自己的地点和旅程。继续？'))){toggle.checked=service.enabled;return}
          toggle.disabled=true;
          try{
            if(!await saveMCP(current=>({...current,services:current.services.map(item=>item.id===service.id?{...item,enabled,...(travel&&(!window.veilMobile||!enabled)?{direct_grant:enabled}:{})}:item)})))toggle.checked=service.enabled;
          }finally{toggle.disabled=false}
        };
        if(service.error){const error=document.createElement('p');error.className='mcp-error';error.textContent=service.error;card.append(error)}
        const details=document.createElement('details');details.className='mcp-service-details';details.dataset.service=service.id;details.open=openIds.has(service.id);
        const summary=document.createElement('summary');summary.textContent='详情';summary.dataset.mcpFocus=`details:${service.id}`;
        if(focusKey===summary.dataset.mcpFocus)restoreFocus=summary;
        const info=document.createElement('p');
        info.textContent=travel?`${tools.length} 个工具 · ${service.direct_grant?'已授权直接调用（停用即撤销）':'直接调用授权已撤销'}`:service.builtin?`${tools.length} 个工具 · VEIL 内置集成`:`${tools.length} 个工具 · ${service.managed?'按具体操作确认':service.permission==='ask'?'每次询问':'直接调用'}`;
        details.append(summary,info);
        if(travel){
          const project=document.createElement('p');
          project.className='mcp-tools';
          project.textContent='旋复 / 乌有乡 · CC BY-NC 4.0（含 VEIL 兼容修正） · https://github.com/yuyixuanfu/nowhere · https://creativecommons.org/licenses/by-nc/4.0/';
          details.append(project)
        }
        if(tools.length){const toolList=document.createElement('p');toolList.className='mcp-tools';toolList.textContent=tools.join('、');details.append(toolList)}
        const actions=document.createElement('div');actions.className='tool-row';
        if(travel&&service.observer_url&&!window.veilMobile){
          const observe=document.createElement('button');
          observe.type='button';
          observe.textContent='查看旅程地图';
          observe.onclick=()=>window.veilDesktop.openNowhere(service.observer_url);
          actions.append(observe)
        }
        if(!window.veilMobile&&!service.builtin&&!service.managed){const edit=document.createElement('button');edit.type='button';edit.textContent='编辑';edit.onclick=()=>openMCPForm(service);
          const remove=document.createElement('button');
          remove.type='button';
          remove.textContent='移除';
          remove.onclick=()=>{
            if(confirm(`移除 MCP 服务 ${service.id}？`))saveMCP(current=>({...current,services:current.services.filter(item=>item.id!==service.id)}))
          };
          actions.append(edit,remove)
        }
        if(window.veilMobile?.appendMCPView?.(service,actions)||actions.childElementCount)details.append(actions);
        card.append(details);list.append(card);
      }
      restoreFocus?.focus({preventScroll:true});
      if(mcpView.services.some(service=>service.status==='connecting'))setTimeout(()=>{if(!document.hidden&&document.body.dataset.currentPage==='mcp')loadMCP()},700);
    }
    function openMCPForm(service=null){
      mcpEditing=service?.id||null;$('mcp-form').hidden=false;$('mcp-form-heading').textContent=service?'编辑本地服务':'添加本地服务';
      $('mcp-id').value=service?.id||'';$('mcp-id').readOnly=Boolean(service);
      $('mcp-command').value=service?.command||'';$('mcp-args').value=(service?.args||[]).join('\n');$('mcp-cwd').value=service?.cwd||'';
      $('mcp-permission').value=service?.permission||'ask';syncVeilSelect($('mcp-permission'));$('mcp-id').focus();
    }
    $('mcp-add').onclick=()=>{if(mcpReady)openMCPForm()};$('mcp-cancel').onclick=()=>{$('mcp-form').hidden=true};$('mcp-refresh').onclick=()=>loadMCP(true);
    $('mcp-enabled').onchange=async()=>{const checked=$('mcp-enabled').checked;if(!await saveMCP(current=>({...current,enabled:checked})))$('mcp-enabled').checked=mcpView.enabled};
    $('mcp-form').onsubmit=async event=>{
      event.preventDefault();if(!mcpReady)return;
      const service={id:$('mcp-id').value.trim(),command:$('mcp-command').value.trim(),args:$('mcp-args').value.split(/\r?\n/).filter(Boolean),cwd:$('mcp-cwd').value.trim()||null,enabled:true,permission:$('mcp-permission').value};
      const editingId=mcpEditing;
      if(await saveMCP(current=>{
        const services=editingId?current.services.map(item=>item.id===editingId?{...service,enabled:item.enabled}:item):[...current.services,service];
        return {...current,services}
      })){
        $('mcp-form').hidden=true;
        mcpEditing=null
      }
    };
    setInterval(()=>{if(!document.hidden&&document.body.dataset.currentPage==='mcp'&&!mcpLoading&&$('mcp-form').hidden)loadMCP()},3000);

    return loadMCP;
  }

  loadMCP = bindServices();
  for (const button of pageButtons) button.onclick = () => go(buttonPage(button));
  initThemePills();
  ensureJumpButtons();
  window.veilDesktop.onShowActivity(() => go('activity', null, true));
  window.veilDesktop.onShowView((page, target) => go(page, target, true));
  window.veilDesktop.onShowSettings(() => go('more', null, true));
  if (detachedView && Object.hasOwn(PAGE_META, detachedView)) {
    document.body.classList.add('detached-window');
    $('detached-header').hidden = false;
    const shortTitle = {chat:'聊天',activity:'活动记录',context:'实时上下文',instructions:'指令',memory:'记忆',
      life:'生活',mcp:'MCP',more:'设置',peter:'角色档案',diagnostics:'诊断'}[detachedView];
    if (shortTitle) $('detached-title').append(' · ' + shortTitle);
    else $('detached-title').textContent = PAGE_META[detachedView].title;
    void go(detachedView, null, true);
  } else if (window.veilMobile) void go('together');
  else {
    void go('chat');
    box.focus();
  }
  poll();
})();
