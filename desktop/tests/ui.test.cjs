'use strict';
const { test } = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs/promises');
const path = require('node:path');

const read = file => fs.readFile(path.join(__dirname, '..', file), 'utf8');
// Style ownership is the last layer that still defines a rule; historical duplicate layers were
// removed in the G1 CSS closeout, so cascade-level assertions read the merged load order.
const CSS_FILES = ['chat.css', 'chat-photo-stack.css', 'desktop-redesign.css', 'desktop-visual-system.css', 'glass.css',
  'workspace-shell.css', 'workspace-mcp.css', 'chat-theme.css', 'chat-archive.css', 'mobile.css', 'vendor-nouislider.css', 'chat-model-controls.css'];
const stylesheetLinks = html => [...html.matchAll(/<link\s+rel="stylesheet"\s+href="([^"]+)"/g)]
  .map(([, href]) => href);
const readCssAll = async () =>
  (await Promise.all(stylesheetLinks(await read('chat.html')).map(read))).join('\n');

test('sticker grid keeps its image rows visible inside the scrolling panel', async () => {
  const [css, js] = await Promise.all([read('desktop-visual-system.css'), read('chat.js')]);
  assert.match(css, /\.composer \.sticker-grid\{[^}]*flex:0 0 auto[^}]*overflow:visible/);
  assert.match(css, /\.composer \.sticker-grid\{[^}]*gap:10px/);
  assert.match(css, /\.composer-tray[^}]*max-height:min\(40vh,320px\)[^}]*overflow-y:auto/);
  assert.match(css, /\.composer \.sticker-cell img\{flex:none;width:56px;height:56px/);
  assert.match(js, /const label=document\.createElement\('span'\);label\.textContent=s\.name;\s*tile\.append\(img,label\)/);
});

test('chat shell exposes appearance CSS, custom background, global and per-page opacity controls', async () => {
  const [html, css, js, main, preload] = await Promise.all([read('chat.html'), read('chat.css'), read('chat.js'), read('main.cjs'), read('desktop-preload.cjs')]);
  assert.deepEqual([...html.matchAll(/class="nav-item[^\"]*" data-page="([^"]+)"/g)].map(match => match[1]),
    ['chat', 'life', 'activity', 'memory', 'peter', 'mcp', 'instructions', 'more', 'context', 'diagnostics']);
  assert.match(html, /自主活动：<b id="header-autonomy-status">/);
  assert.match(html, /id="header-next-wake"/);
  assert.match(html, /id="service-status" hidden/);
  assert.match(html, /id="window-opacity" type="range"/);
  for (const page of ['chat', 'activity', 'context', 'memory', 'mcp', 'more']) assert.match(html, new RegExp(`id="${page}-opacity" type="range"`));
  assert.match(html, /id="bubble-opacity" type="range"/);
  assert.match(html, /id="background-opacity" type="range"/);
  assert.match(html, /id="custom-css"/);
  assert.match(html, /id="choose-background"/);
  assert.match(html, /id="activity-history"/);
  assert.match(html, /data-page-view="life"/);
  assert.match(html, /data-page-view="instructions"/);
  assert.match(html, /id="instr-tab-snapshots"/);
  assert.match(html, /id="instructions-pane-snapshots"/);
  assert.match(await read('chat-inspection.js'), /\/api\/request-snapshots\?limit=/);
  assert.match(main, /\/api\/instructions/);
  assert.match(js, /api\('\/api\/life'/);
  assert.match(html, /id="memory-view"/);
  assert.match(css, /background:transparent/);
  assert.match(css, /--window-alpha:\.88/);
  assert.match(css, /--bubble-alpha:\.9/);
  const cssAll = await readCssAll();
  assert.match(cssAll, /:root\[data-theme="light"\][^}]*background:transparent/);
  assert.match(cssAll, /:root\[data-theme="light"\][^}]*--panel-2:rgb\(var\(--surface-2-rgb\)\/var\(--window-alpha\)\)/);
  assert.match(css, /#window-background/);
  assert.match(js, /localStorage\.setItem\(APPEARANCE_KEY/);
  assert.match(js, /setProperty\('--window-alpha'/);
  assert.match(js, /setProperty\('--bubble-alpha'/);
  assert.ok(js.includes('@import\\b|url\\s*\\('));
  assert.match(js, /pageOpacity\[page\]=appearance\.windowOpacity/);
  assert.match(main, /chat:choose-background/);
  assert.match(main, /8 \* 1024 \* 1024/);
  assert.match(preload, /chooseBackground:.*chat:choose-background/);
  assert.match(html, /style-src 'self' 'nonce-veil-custom-css'/);
});

test('pet provides four continuous corner resize handles and preserves its square bounds', async () => {
  const [html, css, main] = await Promise.all([read('pet.html'), read('pet.css'), read('main.cjs')]);
  assert.equal([...html.matchAll(/class="resize (?:nw|ne|sw|se)"/g)].length, 4);
  assert.match(css, /\.resize\.nw/);
  assert.match(css, /\.resize\.se/);
  assert.match(main, /width: size, height: size/);
  assert.match(main, /petResize = \{ cursor:/);
});

test('every existing tab detaches into the shared chat view and can merge without a second renderer implementation', async () => {
  const [html, css, js, main, preload] = await Promise.all([
    read('chat.html'), read('chat.css'), read('chat.js'), read('main.cjs'), read('desktop-preload.cjs')
  ]);
  assert.match(html, /id="activity-tab"/);
  assert.match(html, /data-activity-filter="memory"/);
  assert.match(html, /data-activity-filter="long_task"/);
  assert.match(html, /id="merge-activity"/);
  assert.match(css, /body\.activity-window/);
  assert.match(js, /detachedView=pageQuery\.get\('detached'\)==='1'\?pageQuery\.get\('view'\):null/);
  assert.match(js, /setPointerCapture/);
  for (const view of ['chat', 'activity', 'context', 'memory', 'more']) assert.match(main, new RegExp(`['"]${view}['"]`));
  assert.match(main, /const viewURL = view => `\$\{chatURL\}\?view=\$\{view\}&detached=1`/);
  assert.match(main, /settings\.detachedBounds/);
  assert.match(main, /settings\.detachedViews/);
  assert.match(main, /current\.showInactive\(\)/);
  assert.match(preload, /detachView:.*view:detach/);
  assert.match(preload, /mergeView:.*view:merge/);
  assert.doesNotMatch(main, /activity\.html/);
});

test('desktop redesign keeps real pages in one shell with a collapsible draggable sidebar and live rail', async () => {
  const [html, css, js, visual, shell] = await Promise.all([read('chat.html'), read('desktop-redesign.css'), read('chat.js'), read('desktop-visual-system.css'), read('workspace-shell.css')]);
  assert.deepEqual(stylesheetLinks(html), CSS_FILES);
  assert.match(html, /id="sidebar-toggle"/);
  assert.match(html, /id="rail-toggle"/);
  assert.match(html, /id="desktop-rail"/);
  assert.match(html, /id="rail-approval"/);
  assert.match(html, /<h1><span data-identity-text="\{character_name\}">角色<\/span><\/h1>/);
  assert.match(html, /data-page="chat"[^>]*><span data-lucide="message-square"><\/span><span class="nav-label">聊天<\/span>/);
  assert.doesNotMatch(html, /和 Peter 聊聊/);
  // G1 CSS closeout: the three-column shell is now owned by the last layer that defines it.
  assert.match(visual, /body\.rail-visible:not\(\.detached-window\):not\(\.sidebar-collapsed\)\{grid-template-columns:208px minmax\(0,1fr\) minmax\(250px,300px\)\}/);
  assert.match(css, /body\.detached-window \.topbar,body\.detached-window \.navigation,body\.detached-window \.desktop-rail/);
  assert.match(visual, /body:not\(\.detached-window\)\{[^}]*background:rgb\(var\(--veil-canvas-rgb\)\/var\(--window-alpha\)\)/);
  assert.match(shell, /body:not\(\.detached-window\) \.topbar \{[^}]*background: var\(--panel\)/);
  assert.match(visual, /body:not\(\.detached-window\) \.page\{[^}]*background:rgb\(var\(--veil-canvas-rgb\)\/var\(--view-alpha,var\(--window-alpha\)\)\)/);
  assert.match(visual, /\.desktop-rail\{[^}]*background:rgb\(var\(--veil-rail-rgb\)\/var\(--window-alpha\)\)/);
  assert.match(visual, /body\.rail-visible:not\(\.detached-window\) \.desktop-rail\{display:flex!important\}/);
  assert.match(visual, /body:not\(\.detached-window\) \.navigation\{position:static;inset:auto;transform:none;grid-column:1;grid-row:1\/4/);
  assert.match(visual, /body\.sidebar-collapsed \.navigation \.nav-item>\[data-lucide\]\{width:100%;height:100%;display:grid;place-items:center\}/);
  assert.doesNotMatch(visual, /#life-view\{padding-left:/);
  assert.match(visual, /grid-template-columns:208px minmax\(0,1fr\);grid-template-rows:64px/);
  assert.match(visual, /\.desktop-rail\{position:static;grid-column:3;grid-row:1\/4/);
  assert.match(css, /body\.detached-window\[data-current-page="chat"\] \.chat-input-shell\{grid-column:2;position:relative;display:flex/);
  assert.match(css, /body:not\(\.detached-window\) \.chat-input-shell\{grid-column:2;position:relative;display:flex/);
  assert.match(visual, /body:not\(\.detached-window\) \.composer,body\.detached-window\[data-current-page="chat"\] \.composer\{display:flex;flex-wrap:wrap/);
  assert.match(css, /body\.detached-window\[data-current-page="chat"\] #voice-hold\{position:absolute;right:2px;bottom:1px;width:32px;height:32px;min-width:32px\}/);
  assert.match(css, /body:not\(\.detached-window\) #voice-hold\{position:absolute;right:2px;bottom:1px;\}/);
  assert.match(visual, /body:not\(\.detached-window\) #send\{grid-column:3;width:38px;height:38px/);
  assert.match(css, /\.voice-tools\{display:none;position:absolute;z-index:12/);
  assert.match(css, /#request-reply\{display:none;position:absolute;z-index:12;left:136px/);
  assert.match(css, /\.veil-select-menu\.open\{display:block\}/);
  assert.match(js, /function enhanceVeilSelects\(root=document\)/);
  assert.match(js, /select\.dispatchEvent\(new Event\('change',\{bubbles:true\}\)\)/);
  assert.match(html, /data-page-view="peter"/);
  assert.match(html, /id="peter-persona"/);
  assert.match(html, /id="peter-ongoing"/);
  const life = await read('chat-life.js');
  // Ticket 385: the form has no owner or mood; who wrote it is automatic, and events may take a time.
  assert.match(life, /id="lf-kind"[\s\S]*?id="lf-time"[\s\S]*?id="lf-repeat"/);
  assert.doesNotMatch(life, /id="lf-owner"|id="lf-mood"/);
  // Calendar dots count date-specific schedule/todos; countdowns live beside repeated todos.
  assert.match(life, /x\.state!=='cancelled'&&\(\(x\.kind==='event'\|\|lifeOneOffNote\(x\)\)&&x\.date===key\|\|x\.repeat==='weekly'&&lifeWeeklyDue\(x,key\)\)/);
  assert.match(life, /lifeAutoRecordEnabled=d\.auto_record_enabled;lifeRevision\+\+/);
  assert.match(visual, /\.life-records\.life-overview\{display:grid;grid-template-columns:minmax\(0,1fr\)[^}]*width:100%;max-width:none/);
  assert.match(css, /\.life-detail\{[^}]*background:rgb\(var\(--veil-canvas-rgb\)\/var\(--view-alpha,var\(--window-alpha\)\)\)!important/);
  assert.match(css, /#life-view \.life-sticky\{padding:18px 0 8px;[^}]*font:15px\/1\.5/);
  assert.doesNotMatch(css, /Segoe Print/);
  assert.match(js, /veil-sidebar-collapsed/);
  assert.match(js, /veil-rail-visible/);
  assert.match(js, /railToggle\.onclick/);
  assert.match(js, /railToggle\.firstElementChild\.dataset\.lucide/);
  assert.match(js, /function setComposerPanel\(panel\)/);
  assert.match(js, /composerTray\.hidden=panel!=='plus';stickerPanel\.hidden=panel!=='stickers'/);
  assert.match(js, /new MutationObserver\(syncDesktopRail\)/);
  assert.match(js, /const outside=event\.clientX<0\|\|event\.clientY<0\|\|event\.clientX>innerWidth\|\|event\.clientY>innerHeight/);
});

test('activity polling preserves expanded rows and restored detached windows remain usable', async () => {
  const [js, main] = await Promise.all([read('chat.js'), read('main.cjs')]);
  assert.match(js, /const activityRowNodes=new Map\(\)/);
  assert.match(js, /activityRowNodes\.get\(key\)/);
  assert.match(js, /list\.insertBefore\(row\.details,cursor\)/);
  assert.doesNotMatch(js, /const list=\$\('activity-timeline'\);list\.replaceChildren\(\)/);
  assert.match(main, /async function showDesktopView\(view, channel\)[\s\S]*?await toggleChat\(\)[\s\S]*?detachedWindows\.get\(view\)[\s\S]*?restored\.focus\(\)[\s\S]*?chat\.webContents\.send\(channel\)/);
  assert.match(main, /showActivity = \(\) => showDesktopView\('activity', 'desktop:show-activity'\)/);
  assert.match(main, /showAppearance = \(\) => showDesktopView\('more', 'desktop:show-settings'\)/);
  assert.match(main, /async function reconnectChat\(event\)[\s\S]*?fromChat\(event\) \|\| detachedViewFromEvent\(event\) === 'chat'/);
});

test('chat polling waits for repeated failures before showing a real disconnect', async () => {
  const js = await read('chat.js');
  assert.match(js, /pollFailures\s*=\s*0/);
  assert.match(js, /pollFailures\s*>=\s*3/);
  assert.match(js, /console\.warn\('event poll failed'/);
  assert.match(js, /console\.error\('event update failed'/);
});

test('screen approval remains a compact fixed-size window with scrollable long text', async () => {
  const [main, css] = await Promise.all([read('main.cjs'), read('screen-pop.css')]);
  assert.match(main, /const width = Math\.min\(520, area\.width\), height = Math\.min\(270, area\.height\)/);
  assert.match(css, /\.popup-content p\s*\{[^}]*max-height:\s*100%;[^}]*overflow:\s*auto/);
  assert.match(css, /\.popup-actions\s*\{\s*height:\s*52px/);
});

test('life overview uses a balanced month grid, round record markers, and a selected-day agenda', async () => {
  const [html, js, css] = await Promise.all([read('chat.html'), read('chat-life.js'), read('desktop-visual-system.css')]);
  assert.match(html, /data-life-kind="all" class="active">总览/);
  assert.match(js, /className='calendar-today'.*?lifeDay=lifeToday\(\)/);
  assert.match(js, /className='life-agenda'/);
  assert.match(js, /calendar-day-number/);
  assert.match(js, /calendar-day-marker/);
  assert.match(js, /agenda-owner/);
  assert.match(css, /life-records\.life-overview\{display:grid;grid-template-columns:minmax\(0,1fr\)[^}]*width:100%;max-width:none[^}]*border:0;[^}]*background:transparent/);
  assert.match(css, /grid-template-areas:'calendar' 'notes' 'agenda'/);
  assert.match(css, /grid-template-areas:'calendar agenda' 'notes agenda'/);
  assert.match(css, /\.life-overview \.life-agenda\{[^}]*max-height:none;overflow:visible[^}]*grid-template-columns:minmax\(0,1fr\)/);
  assert.match(css, /@container \(min-width:940px\)\{\.life-overview \.life-agenda\{grid-template-columns:repeat\(2,minmax\(0,1fr\)\)/);
  assert.match(css, /\.life-agenda-row\{[^}]*border:0;border-radius:9px/);
  assert.match(css, /\.life-calendar-days button\{display:flex;[^}]*height:44px/);
  assert.match(css, /\.calendar-day-number\{[^}]*width:32px;height:32px;[^}]*border-radius:50%/);
  assert.match(css, /\.life-calendar-days button \.calendar-day-marker\{display:block;box-sizing:border-box;width:5px;height:5px;min-height:5px;flex:0 0 5px;padding:0;border-radius:50%/);
  assert.match(css, /\.life-calendar-days button\.has-record::after\{display:none!important;content:none!important\}/);
  assert.match(css, /\.agenda-owner\{flex:none;padding:0 4px;color:var\(--veil-soft\);font-size:11px/);
  assert.match(css, /\.agenda-check\{[^}]*border-radius:50%/);
  assert.match(css, /body:not\(\.detached-window\)\{[^}]*border-radius:18px;overflow:hidden/);
  assert.match(css, /body\.detached-window\{border-radius:18px;overflow:hidden\}/);
  assert.match(css, /life-date\[hidden\]\{display:none!important\}/);
});

test('live context view shows request activity and can be detached read-only', async () => {
  const [html, js, main, css] = await Promise.all([read('chat.html'), read('chat.js'), read('main.cjs'), read('chat.css')]);
  assert.match(html, /id="context-view"[\s\S]*?id="context-turns"/);
  assert.doesNotMatch(html, /id="context-notes"/);
  // The voice-style editor is tall: it must keep its own height, or the next card is drawn over its on/off and save buttons.
  assert.match(css, /#voice-style-block\{flex:0 0 auto;min-height:auto\}/);
  assert.match(js, /renderLiveContext\(s\.live_context\)/);
  assert.match(main, /detachedView === 'context' && !body && \(pathname\?\.startsWith\('\/api\/events\?'\) \|\| pathname\?\.startsWith\('\/api\/request-snapshot'\)\)/);
  assert.match(js, /api\('\/api\/voice-style'/);
  assert.match(main, /'\/api\/voice-style', '\/api\/peter-page', '\/api\/pending-approvals', '\/api\/instructions'\]\.includes\(pathname\)/);
  assert.match(main, /url\.pathname === '\/api\/peter-page'/);
  assert.match(main, /url\.pathname === '\/api\/pending-approvals'/);
  assert.match(main, /detachedView === 'peter'/);
  assert.match(html, /id="pending-approvals-block"/);
  assert.match(js, /veilApprovalsNotify\.createLoader/);
  assert.match(js, /if\(detachedView\)\{\$\('voice-style-control'\)\.hidden=\$\('voice-style-save'\)\.hidden=true/);
});

test('pending decisions can be approved directly above the composer', async () => {
  const vm = require('node:vm');
  const node = () => ({
    dataset: {}, children: [], appendChild(x){ this.children.push(x); }, append(...xs){ this.children.push(...xs); },
    replaceChildren(...xs){ this.children = xs; }
  });
  const nodes = Object.fromEntries(['chat-pending-approvals','pending-approvals-block',
    'pending-approvals-list','pending-approvals-count'].map(id => [id,node()]));
  let selected, decision, clickNotification, focused;
  const window = {veilDesktop:{onOpenApprovals(fn){clickNotification=fn;}},
    setPage(page){selected=page;}, decidePending(id,state){decision=[id,state];}};
  const document = {getElementById:id=>nodes[id],createElement:node,querySelector:()=>null,querySelectorAll:selector=>selector.includes('chat-pending-approvals') ? nodes['chat-pending-approvals'].children : [],hasFocus:()=>true};
  vm.runInNewContext(await read('approvals-notify.js'),{window,document});
  window.veilApprovalsNotify.render([{id:'printer',status:'pending',kind:'enable',prompt:'开启打印机'}, {id:'budget',status:'pending',kind:'budget',prompt:'追加预算'}]);
  const inline=nodes['chat-pending-approvals'];
  assert.equal(inline.hidden,false);
  const buttons=inline.children[0].children[1].children;
  assert.equal(buttons[0].textContent,'同意开启');
  buttons[0].onclick();
  assert.deepEqual(decision,['printer','approved']);
  assert.equal(selected,undefined);
  clickNotification();
  assert.equal(selected,'chat');
  for (const card of inline.children) card.querySelector=()=>({focus(){focused=card.dataset.approvalId;}});
  clickNotification('budget');
  assert.equal(focused,'budget');
  window.veilApprovalsNotify.render([]);
  assert.equal(inline.hidden,true);
  assert.match(await read('chat.html'), /<footer id="composer-footer">\s*<section id="chat-pending-approvals"/);
});

test('life calendar shares records, shows two moods a day, and keeps daily todos in one fixed section (ticket 385)', async () => {
  const [html, js, css] = await Promise.all([read('chat.html'), read('chat-life.js'), read('desktop-visual-system.css')]);
  const emoji = await read('emoji-data.js');
  assert.match(html, /aria-label="只看谁写的"><button data-life-owner="all" aria-pressed="true"[^>]*>全部</);
  assert.match(html, /<script src="emoji-data.js"><\/script>\s*<script src="chat-life.js"><\/script>\s*<script src="chat.js">/);
  assert.match(emoji, /^\/\/ Generated by scripts\/gen_emoji_data.py/);
  assert.ok(emoji.length > 30000, 'the full emoji list ships locally');
  assert.match(js, /ownerFilter=x=>lifeOwner==='all'\|\|lifeActor\(x\)===lifeOwner/);
  assert.match(js, /calendar-day-line/);
  // Clicking a date only selects it; Lan's slot opens the panel, Peter's slot only explains.
  assert.match(js, /slot\.onclick=\(\)=>person==='user'\?openMoodPicker\(day,section\):lifeMoodHint/);
  assert.match(js, /saveMood\(day,on\?'':emoji,picker\)/);
  assert.match(js, /const MOOD_CATEGORIES=\[\['开心'/);
  assert.match(js, /更多 emoji/);
  assert.match(js, /veil-life-recent-emoji/);
  assert.match(js, /if\(lifePicker\)\{lifeRenderDeferred=true;return\}/);
  assert.match(js, /panel\.append\(agenda,lifeDailySection\(dailies,lifeDay,today\),lifeDeadlineSection\(relevant,today\)\)/);
  assert.match(js, /host\.append\(wall,panel\)/);
  assert.match(js, /note\.textContent='没有记录'/);
  assert.match(await read('chat.js'), /line\.onclick=\(\)=>openLifeRecord\(e\.life_id\)/);
  assert.match(js, /window\.veilDesktop\.openLifeRecord\?\.\(id\)/);
  assert.match(js, /api\('\/api\/life',\{find:id\}\)/);
  const [main, preload] = await Promise.all([read('main.cjs'), read('desktop-preload.cjs')]);
  assert.match(main, /ipcMain\.handle\('life:open-record'[\s\S]*?fromChatPage\(event\)[\s\S]*?'desktop:open-life-record'/);
  assert.match(preload, /onOpenLifeRecord: callback => ipcRenderer\.on\('desktop:open-life-record'/);
  assert.match(css, /\.life-day-panel\{min-width:0;display:flex;flex-direction:column/);
  assert.match(css, /\.life-calendar-days \.calendar-day-line\{display:flex/);
  assert.match(css, /\.mood-choice\[aria-pressed="true"\]/);
});

// Ticket 413: the Peter page's delete button did nothing because `for (var index ...)` gave every
// row's click handler the same, final index (splice(items.length, 1)). Banning for(var) in the
// desktop scripts keeps that whole class out, and chat.js already uses let/const everywhere.
test('desktop scripts never loop with var, so a click handler cannot capture a stale index', async () => {
  for (const file of ['chat.js', 'peter-page.js', 'fold-settings.js', 'nowhere-activity.js', 'screen-pop.js']) {
    const js = await read(file);
    assert.doesNotMatch(js, /\bfor\s*\(\s*var\b/, `${file} uses for (var …)`);
  }
});

// The other way a button quietly dies: it is bound to an id that the page does not have, which
// throws at bind time and can leave every later binding in the same block unattached.
test('every id the Peter page looks up exists in chat.html', async () => {
  const [html, js] = await Promise.all([read('chat.html'), read('peter-page.js')]);
  const defined = new Set([...html.matchAll(/id="([^"]+)"/g)].map(match => match[1]));
  const referenced = new Set([...js.matchAll(/\$p\('([A-Za-z][\w-]*)'\)/g)].map(match => match[1]));
  assert.deepEqual([...referenced].filter(id => !defined.has(id)), []);
});

// Ticket 413: finished items are not injected, so the page must not count them as 进行中 either,
// and the shared byte budget must be the same number the model sees.
test('Peter page separates finished items and counts only what the model sees', async () => {
  const [html, js, css] = await Promise.all([read('chat.html'), read('peter-page.js'), read('chat.css')]);
  assert.match(html, /id="peter-ongoing-done"/);
  assert.match(html, /id="peter-ongoing-done-list"/);
  assert.match(js, /function isOpen\(item\) \{ return item\.status === 'active' \|\| item\.status === 'uncertain'; \}/);
  assert.match(js, /items\.filter\(isOpen\)/);
  const counts = js.slice(js.indexOf('function renderCounts()'), js.indexOf('function render(data)'));
  const total = {};
  const bar = {style: {}};
  require('node:vm').runInNewContext(counts + '\nrenderCounts();', {
    $p: id => id === 'peter-learned-total' ? total : bar,
    state: {learned: {
      budgets: {used_bytes: 20, max_bytes: 40, sections: {ongoing: {used_bytes: 20, max_bytes: 40}}},
      ongoing: {items: [{status: 'done', text: 'This item is not part of the model context.'}]},
    }},
  });
  assert.ok(total.textContent.includes('ongoing 20/40B'));
  assert.equal(bar.style.width, '50%');
  assert.doesNotMatch(js, /'archived'/);
  assert.match(css, /\.peter-done\{/);
});

// Ticket 418: a message that starts with a sticker marker used to render all following text in the
// sticker's bare-image style, so the text lost its bubble. The text now gets .msg-sticker-caption;
// sticker-only messages stay bare images.
test('text sent with a sticker keeps its own bubble (ticket 418)', async () => {
  const [js, css, glass] = await Promise.all([read('chat.js'), read('chat.css'), read('glass.css')]);
  assert.match(js, /c\.className='msg-sticker-caption'/);
  assert.match(css, /\.msg\.sticker-msg \.msg-sticker-caption\{[^}]*border:1px solid var\(--line\)[^}]*border-radius:13px/);
  assert.match(css, /\.msg\.sticker-msg \.msg-sticker-caption\{[^}]*white-space:pre-wrap/);
  assert.match(glass, /\.msg\.user\.sticker-msg \.msg-sticker-caption\{background:color-mix\(in srgb, rgb\(var\(--user-rgb\)\) 82%, transparent\)/);
  assert.match(js, /if\(!stickerBubble\(d,text\)\)d\.innerHTML=render\(text\)/);
  assert.match(glass, /\.msg\.sticker-msg \.msg-sticker-caption\{background:color-mix/);
});

// Ticket 422: one "recall = 0" must not read as "no relationship background this turn", and the
// stable base has to be editable from the Peter page (confirm, guess, no longer true).
test('context diagnostics separate the relationship base and model-selected recall', async () => {
  const [js, html, page] = await Promise.all([read('chat.js'), read('chat.html'), read('peter-page.js')]);
  assert.match(js, /关系底色/);
  assert.match(js, /相关召回/);
  assert.match(js, /扩展候选/);
  assert.doesNotMatch(js, /没有自然浮现/);
  assert.match(html, /id="peter-relationship"/);
  assert.match(html, /id="peter-relationship-save"/);
  assert.match(page, /action: 'save_relationship'/);
  assert.match(page, /'不再适用'/);
  // Review fix: an item's evidence stays visible on the page, and her own edit is the only one relabelled.
  assert.match(page, /有来源可查/);
  assert.match(page, /item\.sources\.join/);
  // Review: a preserved relationship row keeps its old timestamp, so a concurrent chat change is
  // still caught by the concurrency check instead of being overwritten.
  assert.match(page, /data\.learned\.relationship\.updated_at = keptUpdatedAt/);
});

// Ticket 422 review: assert the actual summary strings, not just that a word exists in the file.
// An old diagnostic row that has no relationship_base field must not read as "0 items".
test('the recall summary keeps the relationship base separate from selected recall', async () => {
  const src = await read('chat.js');
  const extract = name => {
    const match = src.match(new RegExp('function ' + name + '\\(r\\)\\{[\\s\\S]*?\\n\\}'));
    assert.ok(match, name + ' not found');
    return new Function(match[0] + '; return ' + name + ';')();
  };
  const recallText = extract('recallText');
  assert.match(recallText({ relationship_base: { items: ['r1', 'r2'], chars: 20 }, ombre: [], dropped: [] }),
    /关系底色 2 条/);
  assert.match(recallText({ relationship_base: { items: [], reason: 'no_items' }, ombre: [], dropped: [] }),
    /关系底色 0 条（no_items）/);
  const old = recallText({ ombre: [], dropped: [] });
  assert.match(old, /关系底色未记录/);
  assert.doesNotMatch(old, /关系底色 0 条/);
  const details = extract('recallDetails');
  assert.match(details({ relationship_base: { items: ['r1'], chars: 5, tokens: 2 } }),
    /关系底色：存储 \? .*注入 1/);
  assert.match(details({ relationship_base: {
    stored_count: 2, active_count: 1, preselected_items: ['r1'], selected_items: [], items: [],
    dropped: [{ id: 'r1', reason: 'space' }], reason: 'space',
  } }), /存储 2 \/ 有效 1 \/ 初选 1 \/ 选中 0 \/ 注入 0.*space/);
  assert.match(details({}), /关系底色：未记录/);
});

// Diagnostics owns maintenance handoffs. Render ledger text without injecting HTML.
test('diagnostics labels unconfirmed links and copies a server report', async () => {
  const [html, js, page, main, preload] = await Promise.all([
    read('chat.html'), read('chat.js'), read('diagnostics-page.js'), read('main.cjs'), read('desktop-preload.cjs')]);
  assert.match(html, /data-page-view="diagnostics"/);
  for (const id of ['diag-copy', 'diag-refresh', 'diag-modules', 'diag-config', 'diag-issues', 'diag-links', 'diag-detail'])
    assert.match(html, new RegExp('id="' + id + '"'), id);
  assert.match(html, /<script src="diagnostics-page\.js"><\/script>/);
  assert.ok(html.indexOf('chat.js') < html.indexOf('diagnostics-page.js'));
  assert.match(js, /'diagnostics'[^\]]*\]\.includes\(name\)/);
  assert.match(js, /window\.diagnosticsLoad\(\)/);
  assert.match(page, /fetchJson\('\/api\/diagnostics\/overview'\)/);
  assert.match(page, /fetchJson\('\/api\/diagnostics\/report\?scope=overview&hours=72'\)/);
  assert.match(page, /scope=issue&id=/);
  assert.match(page, /可能关联，未经确认/);
  assert.match(page, /veilDesktop\.copyText/);
  assert.doesNotMatch(page, /innerHTML\s*\+?=|insertAdjacentHTML|outerHTML\s*=/);
  assert.match(main, /\/api\/diagnostics\/overview/);
  assert.match(main, /\/api\/diagnostics\/report/);
  assert.match(main, /chat:open-maintenance/);
  assert.match(main, /url\.hostname !== '127\.0\.0\.1' && url\.hostname !== 'localhost'/);
  assert.match(preload, /openMaintenance: url => ipcRenderer\.invoke\('chat:open-maintenance'/);
});


test('diagnostics reads fail loudly and only configured maintenance links open (ticket 432 review)', async () => {
  const [page, main, icons, css] = await Promise.all([
    read('diagnostics-page.js'), read('main.cjs'), read('icons.js'), read('chat.css')]);
  assert.match(page, /response\.ok !== true/);
  assert.match(page, /function renderFailure/);
  assert.match(page, /诊断读取失败/);
  assert.match(page, /renderFailure\(error/);
  assert.match(page, /openMaintenance\(item\.id\)/);
  assert.doesNotMatch(page, /openMaintenance\(item\.url\)/);
  assert.match(page, /chain\.request_ids/);
  // The renderer may only name a configured entry; the destination is looked up server-side.
  assert.match(main, /chat:open-maintenance'[\s\S]{0,600}\/api\/diagnostics\/links/);
  assert.match(main, /chat:open-maintenance', async \(event, id\)/);
  // Wake ids carry a plus sign, so the trace allowlist must accept it.
  assert.ok(main.includes('A-Za-z0-9_:.+'), 'trace id pattern must allow the wake format');
  // A single record may never copy empty text and then claim success.
  assert.match(page, /if \(!body\.text\) throw/);
  // The nav icon must exist, otherwise it silently becomes "more-horizontal".
  assert.match(icons, /stethoscope:/);
  // The page needs its own background, like every other page, so the transparent
  // window does not show through.
  assert.match(css, /#diagnostics-view\{background:rgb\(var\(--surface-2-rgb\)\/var\(--view-alpha,var\(--window-alpha\)\)\)\}/);
  assert.match(css, /#diagnostics-view\{padding:17px\}/);
  // The system rows put label and value in .head, so the grid belongs there.
  assert.match(css, /#diagnostics-view \.diag-system \.context-row \.head\{display:grid;grid-template-columns:76px 1fr/);
});

test('diagnostics page renders dependencies, recovery actions, log query filters and Brain/budget links (S2)', async () => {
  const [page, html, js] = await Promise.all([read('diagnostics-page.js'), read('chat.html'), read('chat.js')]);
  assert.match(html, /id="diag-recovery"/);
  assert.doesNotMatch(html, /id="diag-cost"/);
  assert.match(html, /id="diag-filters"/);
  assert.match(js, /function setPage\(name\)[\s\S]*if\(name==='diagnostics'&&window\.diagnosticsLoad\)window\.diagnosticsLoad\(\)/);
  assert.match(page, /'diag-hours'/);
  assert.match(page, /'diag-module'/);
  assert.match(page, /\/api\/diagnostics\/issues\?hours=/);
  assert.match(page, /&hours='\s*\+\s*encodeURIComponent\(copyHours\)/);
  assert.doesNotMatch(page, /\/api\/budget\/summary/);
  assert.match(page, /veilWorkspace\.go\('brain-health'\)/);
  assert.match(page, /veilWorkspace\.go\('workspace-budget'\)/);
  assert.match(page, /上游影响：/);
  assert.match(page, /自动恢复/);
  assert.match(page, /待人工/);
});

test('model settings fetch relay models without a text-only input dropdown', async () => {
  const [html, js, main] = await Promise.all([read('chat.html'), read('chat-model-settings.js'), read('main.cjs')]);
  assert.match(html, /id="endpoint-fetch"/);
  assert.match(html, /id="model-fetch-btn"/);
  assert.match(html, /id="model-fetch-filter"/);
  assert.match(html, /id="model-reasoning-field"/);
  assert.doesNotMatch(html, /id="(?:builtin-)?model-modalities"/);
  assert.doesNotMatch(js, /\$\('(?:builtin-)?model-modalities'\)/);
  assert.match(js, /\/api\/models\/fetch/);
  assert.doesNotMatch(html, /id="save-limits"/);
  const modelPayload = js.slice(js.indexOf('function modelsPayload()'), js.indexOf('function openBuiltinForm'));
  assert.ok(modelPayload.includes('function modelsPayload()'));
  assert.doesNotMatch(modelPayload, /\blimits:/, 'model saves must not resend cached budget limits');
  assert.match(html, /id="open-budget-settings"/);
  assert.match(main, /'\/api\/models\/fetch'/);
});


test('catalog sizing preserves manual input and ignores a cancelled endpoint edit', async () => {
  const vm = require('node:vm');
  const script = (await read('chat-model-settings.js')).replace('  return renderModels;', `
    return { setup(view){modelsView=view}, openEndpointForm, openModelForm };
  `);
  const node = ()=>({value:'',dataset:{},children:[],append(x){this.children.push(x)},
    replaceChildren(...items){this.children=items},setAttribute(){},focus(){}});
  const nodes=new Map();
  const $=id=>{if(!nodes.has(id))nodes.set(id,node());return nodes.get(id)};
  const saved=[];
  const endpoint={id:'e1',name:'Relay',base_url:'https://saved.invalid/v1'};
  const ctx={window:{},document:{createElement:node,querySelectorAll:()=>[]}};
  vm.runInNewContext(script,ctx);
  const settings=ctx.window.createVeilModelSettings({$,syncVeilSelect(){},isStopping:()=>false,add(){},
    api:async(path,body)=>{
      if(path==='/api/models/fetch'){
        const models=body.base_url?[{id:'unknown',max_output_tokens:1}]:
          [{id:'unknown'},{id:'sized',max_input_tokens:480000,max_output_tokens:25000}];
        return {ok:true,json:async()=>({ok:true,models})};
      }
      saved.push(JSON.parse(JSON.stringify(body)));
      return {ok:false,json:async()=>({})};
    }});
  settings.setup({endpoints:[endpoint],models:[],use:{},output_limit_overrides:{}});
  settings.openEndpointForm(endpoint);
  $('endpoint-url').value='https://unsaved.invalid/v1';
  await $('endpoint-fetch').onclick();
  $('endpoint-cancel').onclick();
  settings.openModelForm(null);
  $('model-name').value='unknown';
  $('model-max-input').value='120000';
  await $('model-form').onsubmit({preventDefault(){}});
  assert.equal(saved.at(-1).models[0].max_input_tokens,120000);
  assert.equal(saved.at(-1).models[0].provider_output_tokens,undefined);
  await $('model-fetch-btn').onclick();
  $('model-fetch-list').children[0].onclick();
  assert.equal($('model-max-input').value,'120000');
  $('model-fetch-list').children[1].onclick();
  $('model-max-input').value='';
  await $('model-form').onsubmit({preventDefault(){}});
  assert.equal(saved.at(-1).models[0].max_input_tokens,480000);
  assert.equal(saved.at(-1).models[0].provider_output_tokens,25000);
});

test('two different requests with the same error text both stay visible, and a repeated event renders once', async () => {
  const vm = require('node:vm');
  const script = await read('chat.js');
  const start = script.indexOf('function add(kind,text,id,time');
  const end = script.indexOf('function traceBlock(', start);
  assert.ok(start > 0 && end > start, 'add() slice');
  const makeNode = () => ({ children: [], className: '', dataset: {}, textContent: '',
    appendChild() {}, append() {}, prepend() {}, querySelector() { return null; }, replaceChildren() {} });
  const col = { children: [], insertBefore(child) { this.children.push(child); child.parentNode = this; child.nextSibling = null; } };
  const ctx = { col, typing: null, pendingTextBubbles: new Map(), displayedErrorRequests: new Set(), displayedEventIds: new Set(),
    document: { createElement: () => makeNode() }, timelineEnd: () => null, syncMessageReceipt() {},
    selectedMessageIds: new Set(), render: value => value, updateFavoriteBadge() {}, queueBubbleTranslation() {},
    stickerBubble: () => false, previousMessage: null, window: {} };
  vm.createContext(ctx);
  vm.runInContext(script.slice(start, end), ctx);
  assert.ok(ctx.add('error', '同样的错误', 11, null, null, null, 'request-a'));
  assert.ok(ctx.add('error', '同样的错误', 12, null, null, null, 'request-b'),
    'different requests with the same text must both render');
  assert.equal(ctx.add('error', '同样的错误', 12, null, null, null, 'request-b'), undefined,
    'the same event/request must render once');
  assert.equal(ctx.add('error', '同样的错误', 11, null, null, null, 'request-a'), undefined,
    'a repeated delivery of the same request must render once');
});

test('pending approvals read failure is shown instead of looking like there are no requests', async () => {
  const vm = require('node:vm');
  const nodes = {};
  const makeNode = id => (nodes[id] = { id, hidden: false, children: [], textContent: '',
    appendChild(x) { this.children.push(x); }, append() {}, replaceChildren(...xs) { this.children = xs; },
    setAttribute() {}, querySelector() { return null; } });
  for (const id of ['pending-approvals-block', 'pending-approvals-list', 'pending-approvals-count',
    'chat-pending-approvals']) makeNode(id);
  const window = { veilDesktop: { onOpenApprovals() {} } };
  const document = { getElementById: id => nodes[id], hasFocus: () => true,
    createElement: () => ({ children: [], className: '', appendChild(x) { this.children.push(x); }, append() {} }) };
  vm.runInNewContext(await read('approvals-notify.js'), { window, document });
  window.veilApprovalsNotify.render([], true);
  assert.equal(nodes['pending-approvals-block'].hidden, false);
  assert.match(nodes['pending-approvals-count'].textContent, /没读到/);
  window.veilApprovalsNotify.render([], false);
  assert.equal(nodes['pending-approvals-block'].hidden, true);
});

test('windows app refresh preserves old state and discards a stale failure', async () => {
  const vm = require('node:vm');
  const script = await read('chat.js');
  const start = script.indexOf('let windowsAppsSeq=');
  const end = script.indexOf('\nloadWindowsApps();',start);
  const nodes = {};
  const makeNode = () => ({ children: [], textContent: '',
    before(node) { nodes[node.id] = node; }, remove() { delete nodes[this.id]; },
    append(...xs) { this.children.push(...xs); } });
  nodes['windows-apps-list'] = makeNode();
  nodes['windows-apps-candidates'] = makeNode();
  nodes['windows-apps-list'].textContent = 'previous list';
  const pending = [];
  const ctx = { $: id => nodes[id], document: { createElement: makeNode },
    api: () => new Promise(resolve => pending.push(resolve)) };
  vm.createContext(ctx);
  vm.runInContext(script.slice(start, end), ctx);
  const fail = { ok: false, status: 503 };
  const ok = { ok: true, json: async () => ({ apps: [] }) };
  let readResult = ctx.loadWindowsApps();
  pending.shift()(fail);
  await readResult;
  assert.equal(nodes['windows-apps-list'].textContent, 'previous list');
  assert.equal(nodes['windows-apps-error'].children[0].textContent, '重试');
  const stale = ctx.loadWindowsApps();
  const latest = ctx.loadWindowsApps();
  const [oldReply, newReply] = pending.splice(0);
  newReply(ok);
  await latest;
  oldReply(fail);
  await stale;
  assert.equal(nodes['windows-apps-error'], undefined);
});

test('desktop UI fixes: memory delete wording, on-demand health, fold-settings, glance status, and life-done', async () => {
  const [brainJs, diagJs, foldJs, chatJs] = await Promise.all([
    read('workspace-brain.js'),
    read('workspace-brain-diagnostics.js'),
    read('fold-settings.js'),
    read('chat.js'),
  ]);
  assert.doesNotMatch(brainJs, /btn\('申请删除'/);
  assert.match(brainJs, /btn\('删除', 'sm danger'\)/);
  assert.match(diagJs, /btn\('立即全面检查'/);
  assert.match(foldJs, /title==='模型'\|\|title==='外观'/);
  assert.doesNotMatch(chatJs, /prompt\('填写完成依据：'\)/);
  assert.doesNotMatch(chatJs, /全局自主活动暂停中/);
});


test('a saved voice deleted on restart gets a re-record prompt instead of a false retry', async () => {
  const vm = require('node:vm');
  const js = await read('chat.js');
  const button = {remove() {this.removed = true;}};
  const nodes = {
    '.voice-status': {textContent:'', classList:{toggle() {}}},
    '.voice-retry': button,
    '.voice-transcript': {},
  };
  const wrap = {querySelector: key => nodes[key] || null, closest: () => msg};
  const msg = {querySelector: () => wrap};
  const media = {id:'fictional-voice', transcription_error:'try again'};
  const ctx = {unsentVoiceBlobs: new Map(), api: async () => ({status: 404, ok: false, json: async () => ({error:'invalid voice'})})};
  vm.createContext(ctx);
  vm.runInContext(await read('chat-voice.js') +
    js.slice(js.indexOf('async function retryVoice'), js.indexOf("voiceHold.addEventListener('click'")), ctx);
  await ctx.retryVoice(media, button, wrap);
  assert.equal(nodes['.voice-status'].textContent, '录音已不存在，请重新录制');
  assert.equal(button.removed, true);
});

test('a confirmed timeline receipt wins over a late photo HTTP failure; an unconfirmed send remains retryable', async () => {
  const vm = require('node:vm');
  const script = await read('chat-photos.js');
  const confirmed = new Set();
  const requests = [];
  let response;
  const ctx = {
    uploadImage: async () => ({id:'uploaded-photo'}),
    findMessageBubble: id => confirmed.has(id) ? {dataset:{messageId:id}} : null,
    api: async (_path, body) => { requests.push(body); return response; },
  };
  vm.runInNewContext(script.slice(script.indexOf('async function sendOneImage('), script.indexOf('async function sendPhotoGroup(')), ctx);
  const pending = {photoRequestId:'pending-photo',media:{id:'uploaded-photo'}};
  response = {ok:false,status:503,json:async () => ({error:'storage'})};
  await assert.rejects(ctx.sendOneImage(pending,'first caption'), /storage/);
  assert.equal(pending.requestPayload, null);
  response = {ok:true,json:async () => ({})};
  await ctx.sendOneImage(pending,'edited retry');
  assert.equal(requests[1].request_id, requests[0].request_id);
  assert.equal(requests[1].text, 'edited retry');
  const delivered = {photoRequestId:'received-photo',media:{id:'uploaded-photo'}};
  let release;
  const body = new Promise(resolve => { release = resolve; });
  response = {ok:false,status:503,json:() => body};
  const send = ctx.sendOneImage(delivered,'keep this caption');
  await Promise.resolve();
  await Promise.resolve();
  confirmed.add('received-photo');
  release({error:'storage'});
  await send;
  assert.equal(delivered.requestPayload.caption, 'keep this caption');
});

test('an acknowledged text with a late HTTP error does not restore the draft or reuse its ID', async () => {
  const vm = require('node:vm');
  const script = await read('chat.js');
  const box = {value:'same text'};
  const sends = [];
  const errors = [];
  const pendingTextBubbles = new Map();
  const confirmed = new Map();
  let next = 0;
  let acknowledge = true;
  const ctx = {
    box, selectedImages: [], sending:false, stopReplyInFlight:false, stopping:false, stopped:false,
    choosingImage:false, voiceSending:false, busy:false, pendingQuote:null, draftRequests:new Map(),
    pendingTextBubbles, window:{},
    newMessageId: () => 'send-'+ ++next,
    rememberBubbleOrigin(){}, setBusy(){}, flushRevealQueue(){}, resizeBox(){}, reportTyping(){},
    clearQuote(){}, syncMessageReceipt(){}, scrollIfFollowing: fn => fn(),
    renderBubbleWithMotion: (_event, fn) => fn(),
    findMessageBubble: id => confirmed.get(id),
    takePendingText(id){const node=pendingTextBubbles.get(id); pendingTextBubbles.delete(id); return node;},
    add(kind){if(kind==='error')errors.push(kind);return {remove(){}};},
    async api(_path, {request_id}){
      sends.push(request_id);
      if(acknowledge){
        const node = ctx.takePendingText(request_id);
        node.dataset = {messageId:request_id};
        confirmed.set(request_id,node);
      }
      return {ok:false,status:503,json:async () => ({error:'storage'})};
    },
  };
  vm.runInNewContext(script.slice(script.indexOf('async function send(text)'), script.indexOf("$('new-chat').onclick=")), ctx);
  await ctx.send();
  assert.equal(box.value,'');
  assert.deepEqual(errors,[]);
  box.value = 'same text';
  acknowledge = false;
  await ctx.send();
  assert.notEqual(sends[1], sends[0]);
  assert.equal(box.value,'same text');
  assert.equal(errors.length,1);
  acknowledge = true;
  await ctx.send();
  assert.equal(sends[2], sends[1], 'reuse id only when retrying an unconfirmed delivery');
  assert.equal(box.value,'');
});


test('late voice failure must not overwrite the confirmed message with a retry state', async () => {
  const vm = require('node:vm');
  const ctx = {
    api: async () => {throw new Error('offline');},
    findMessageBubble: id => id === 'voice-send-confirmed' ? {} : null,
  };
  vm.runInNewContext(await read('chat-voice.js'), ctx);
  const confirmed = {id:'confirmed', delivery_error:'stale'};
  await ctx.sendVoice(confirmed);
  assert.equal(confirmed.delivery_error, '');
  await assert.rejects(ctx.sendVoice({id:'not-yet'}), /offline/);
});
