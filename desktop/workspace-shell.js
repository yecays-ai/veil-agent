/* ==========================================================================
   VEIL Unified Workspace Shell (Stage 3 Production)
   - Three workspace groups (日常 / VEIL BRAIN / 管理) using real DOM nodes
   - Nocturne curved Level-2 subnav with smooth indicator animation
   - 4-theme switcher (rose / gold / blue / night) + detach view trigger
   - Activity control cards + timeline layout + scroll jump helpers
   - Budget, #446 Inventory, Workbench & Safety workspaces (strictly safe DOM)
   ========================================================================== */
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

  let initialized = false;
  let currentPage = 'chat';
  let customSections = new Map();
  let navExtButtons = new Map();
  let jumpRoot = null;
  let jumpUp = null;
  let jumpDown = null;
  let requestFn = null;
  let nativeSetPageFn = null;
  let indicatorRaf = 0;

  function el(tag, className, text) {
    const node = document.createElement(tag);
    if (className) node.className = className;
    if (text !== undefined && text !== null) node.textContent = text;
    return node;
  }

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
    const modeSelect = document.getElementById('theme-mode');
    if (modeSelect && ['rose', 'gold', 'blue', 'night', 'light', 'dark'].includes(modeSelect.value)) {
      modeSelect.dataset.syncingTheme = 'true';
      modeSelect.value = themeId === 'night' ? 'dark' : 'light';
      delete modeSelect.dataset.syncingTheme;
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
    const entry = ensureCustomSection(page);
    const req = requestFn || ((url, opt) => fetch(url, opt));
    if (window.veilBrain?.isBrainPage?.(page)) {
      await window.veilBrain.renderPage(page, entry.host, req);
      return;
    }
    if (page === 'workspace-budget' && typeof window.renderWorkspaceBudget === 'function') {
      await window.renderWorkspaceBudget(entry.host, req);
    }
  }

  function showCustomSection(activeCustomPage) {
    for (const [page, { section }] of customSections) {
      section.hidden = page !== activeCustomPage;
    }
    for (const [page, btn] of navExtButtons) {
      btn.setAttribute('aria-current', String(page === activeCustomPage));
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
      const page = document.body.dataset.currentPage || currentPage;
      if (page === 'chat') return document.getElementById('log');
      if (CUSTOM_PAGES.has(page)) return customSections.get(page)?.section || null;
      return [...document.querySelectorAll('.page:not(.workspace-view)')].find(p => !p.hidden) || null;
    };
    const updateJump = () => {
      const page = document.body.dataset.currentPage || currentPage;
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
      updateSubnav(currentPage);
    });
    window.__veilUpdateJump = updateJump;
  }

  const detachedPage = new URLSearchParams(location.search).get('detached') === '1'
    ? new URLSearchParams(location.search).get('view') : null;
  const pairedPages = ['memory', 'workspace-events'];

  async function go(page, target, received = false) {
    if (!PAGE_META[page] || !nativeSetPageFn) return false;
    const sharedReader = pairedPages.includes(detachedPage) && pairedPages.includes(page);
    const separate = (document.body.dataset.detachedViews || '').split(' ').includes(page);
    if (!received && page !== detachedPage && !sharedReader && (detachedPage || separate)) {
      try {
        if (await window.veilDesktop.focusView(page, target)) return true;
      } catch { /* a failed route must be visible */ }
      window.notify?.('无法打开目标页面', 'error');
      return false;
    }
    if (document.body.dataset.currentPage === 'peter' && page !== 'peter' &&
        await window.peterLeaveGuard?.() === 'cancel') return false;
    nativeSetPageFn(page);
    if (document.body.dataset.currentPage !== page) return false;
    if (page === 'peter') window.peterLoadPage?.();
    if (page === 'life') window.loadLife?.();
    if (page === 'together') window.veilChatArchive.loadTogether();
    if (page === 'mcp') window.loadMCP?.();
    const open = { memory: 'openMemory', 'workspace-events': 'openEvent', 'brain-recall': 'openRecallTurn' }[page];
    if (target && open) window.veilBrain?.[open]?.(target);
    if (target && page === 'instructions') window.veilOpenSnapshot?.(target);
    return true;
  }

  function onPage(page) {
    currentPage = page;
    if (!CUSTOM_PAGES.has(page)) {
      showCustomSection(null);
    } else {
      // Render first: a page that is not cached yet is created inside renderCustomPage,
      // so showing it before the render would leave the section hidden on first entry.
      renderCustomPage(page);
      showCustomSection(page);
    }
    if (page === 'activity') return;
    updateSubnav(page);
    window.__veilUpdateJump?.();
  }

  function init(options = {}) {
    if (initialized) return;
    initialized = true;
    requestFn = options.request || ((url, opt) => fetch(url, opt));
    nativeSetPageFn = options.setPage || null;
    for (const btn of document.querySelectorAll('[data-workspace-page]')) {
      const page = btn.dataset.workspacePage;
      if (!page) continue;
      navExtButtons.set(page, btn);
      btn.addEventListener('click', () => go(page));
    }
    initThemePills();
    ensureJumpButtons();

    updateSubnav(currentPage);
  }

  window.veilWorkspace = {
    init,
    go,
    onPage,
    isCustom: page => CUSTOM_PAGES.has(page),
    refreshSubnav: () => updateSubnav(currentPage),
    applyVisualTheme: applyVisualThemeState,
    openMemory: id => go('memory', id),
    openEvent: id => go('workspace-events', id),
    openRecallTurn: id => go('brain-recall', id),
  };

  if (typeof window.workspaceRequest === 'function' && typeof window.veilSetPage === 'function') {
    window.veilWorkspace.init({ request: window.workspaceRequest, setPage: window.veilSetPage });
    if (window.veilMobile && document.body.dataset.currentPage === 'together') go('together');
    window.veilBrain?.mountMemoryLibraryAddon?.(window.workspaceRequest);
    if (CUSTOM_PAGES.has(detachedPage)) {
      document.body.classList.add('detached-window');
      document.getElementById('detached-header').hidden = false;
      document.getElementById('detached-title').textContent = PAGE_META[detachedPage].title;
      go(detachedPage);
    }

  }
})();
