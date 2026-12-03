'use strict';
const { test } = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs/promises');
const path = require('node:path');

const read = file => fs.readFile(path.join(__dirname, '..', file), 'utf8');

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
    ['chat', 'peter', 'activity', 'context', 'instructions', 'memory', 'life', 'mcp', 'diagnostics', 'more']);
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
  assert.match(js, /\/api\/request-snapshots\?limit=/);
  assert.match(main, /\/api\/instructions/);
  assert.match(js, /api\('\/api\/life'/);
  assert.match(html, /id="memory-list"/);
  assert.match(css, /background:transparent/);
  assert.match(css, /--window-alpha:\.88/);
  assert.match(css, /--bubble-alpha:\.9/);
  assert.match(css, /:root\[data-theme="light"\][^}]*background:transparent/);
  assert.match(css, /:root\[data-theme="light"\][^}]*--panel-2:rgb\(var\(--surface-2-rgb\)\/var\(--window-alpha\)\)/);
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

test('daily memory view reads Ombre catalog and exact records without the legacy /memory command', async () => {
  const [html, main, web, native] = await Promise.all([
    read('chat.html'), read('main.cjs'), fs.readFile(path.join(__dirname, '..', '..', 'veil', 'server', 'web_agent.py'), 'utf8'),
    fs.readFile(path.join(__dirname, '..', '..', 'veil', 'brain', 'memory_native.py'), 'utf8')
  ]);
  assert.match(html, /data-memory-group="all"/);
  assert.match(html, /data-memory-group="recent"/);
  assert.match(main, /\/api\/memory\/panel/);
  assert.match(main, /'\/api\/memory\/edit', '\/api\/memory\/delete'/);
  assert.match(main, /\/api\/memory\/catalog/);
  assert.match(main, /\/api\/memory\/read/);
  assert.match(web, /panel_entries/);
  assert.match(web, /memory_catalog/);
  assert.match(web, /memory_read/);
  assert.match(native, /def _visible_records\(/);
  assert.doesNotMatch(html, /data-cmd="\/memory"/);
  // Ticket 427: Ombre's own dashboard entry is removed from the memory page.
  assert.doesNotMatch(html, /高级管理 · Ombre Dashboard/);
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
  const [html, css, js, visual] = await Promise.all([read('chat.html'), read('desktop-redesign.css'), read('chat.js'), read('desktop-visual-system.css')]);
  assert.match(html, /href="desktop-redesign\.css"/);
  assert.match(html, /href="desktop-visual-system\.css"/);
  assert.match(html, /id="sidebar-toggle"/);
  assert.match(html, /id="rail-toggle"/);
  assert.match(html, /id="desktop-rail"/);
  assert.match(html, /id="rail-approval"/);
  assert.match(html, /<h1>Peter<\/h1>/);
  assert.match(html, /data-page="chat"[^>]*><span data-lucide="message-square"><\/span><span class="nav-label">聊天<\/span>/);
  assert.match(html, /data-memory-group="all">全部<\/button><button data-memory-group="recent">最近<\/button><button data-memory-group="events">经历<\/button><button data-memory-group="archived">已归档<\/button><button id="memory-reload"/);
  assert.doesNotMatch(html, /和 Peter 聊聊/);
  assert.match(css, /grid-template-columns:clamp\(176px,17vw,232px\) minmax\(0,1fr\) clamp\(250px,21vw,304px\)/);
  assert.match(css, /body\.detached-window \.topbar,body\.detached-window \.navigation,body\.detached-window \.desktop-rail/);
  assert.match(visual, /--veil-canvas:#fbf8f3/);
  assert.match(visual, /--veil-accent:#596f5b/);
  assert.match(visual, /body:not\(\.detached-window\)\{[^}]*background:rgb\(var\(--veil-canvas-rgb\)\/var\(--window-alpha\)\)/);
  assert.match(visual, /body:not\(\.detached-window\) \.topbar\{[^}]*background:rgb\(var\(--surface-rgb\)\/var\(--window-alpha\)\)/);
  assert.match(visual, /body:not\(\.detached-window\) \.page\{[^}]*background:rgb\(var\(--veil-canvas-rgb\)\/var\(--view-alpha,var\(--window-alpha\)\)\)/);
  assert.match(visual, /\.desktop-rail\{[^}]*background:rgb\(var\(--veil-rail-rgb\)\/var\(--window-alpha\)\)/);
  assert.match(visual, /body\.rail-visible:not\(\.detached-window\) \.desktop-rail\{display:flex!important\}/);
  assert.match(visual, /body:not\(\.detached-window\) \.navigation\{position:static;inset:auto;transform:none;grid-column:1;grid-row:1\/4/);
  assert.match(visual, /body\.sidebar-collapsed \.navigation \.nav-item>\[data-lucide\]\{width:100%;height:100%;display:grid;place-items:center\}/);
  assert.doesNotMatch(visual, /#life-view\{padding-left:/);
  assert.match(visual, /\.life-filter\{gap:3px;padding:0;border:0/);
  assert.match(visual, /grid-template-columns:208px minmax\(0,1fr\);grid-template-rows:64px/);
  assert.match(visual, /\.desktop-rail\{position:static;grid-column:3;grid-row:1\/4/);
  assert.match(css, /body\.detached-window\[data-current-page="chat"\] \.chat-input-shell\{grid-column:2;position:relative;display:flex/);
  assert.match(css, /body:not\(\.detached-window\) \.chat-input-shell\{grid-column:2;position:relative;display:flex/);
  assert.match(css, /grid-template-columns:36px minmax\(0,1fr\) 38px/);
  assert.match(css, /body\.detached-window\[data-current-page="chat"\] #voice-hold\{position:absolute;right:2px;bottom:1px;width:32px;height:32px;min-width:32px\}/);
  assert.match(css, /body:not\(\.detached-window\) #voice-hold\{position:absolute;right:2px;bottom:1px;width:32px;height:32px;min-width:32px\}/);
  assert.match(css, /#send\{grid-column:3;width:38px;height:38px/);
  assert.match(css, /\.voice-tools\{display:none;position:absolute;z-index:12/);
  assert.match(css, /#request-reply\{display:none;position:absolute;z-index:12;left:136px/);
  assert.match(css, /\.veil-select-menu\.open\{display:block\}/);
  assert.match(js, /function enhanceVeilSelects\(root=document\)/);
  assert.match(js, /select\.dispatchEvent\(new Event\('change',\{bubbles:true\}\)\)/);
  assert.equal([...html.matchAll(/<select\b/g)].length, 18, 'all static dropdowns are accounted for');
  assert.match(html, /data-page-view="peter"/);
  assert.match(html, /id="peter-persona"/);
  assert.match(html, /id="peter-ongoing"/);
  // Ticket 385: the form has no owner or mood; who wrote it is automatic, and events may take a time.
  assert.match(js, /id="lf-kind"[\s\S]*?id="lf-time"[\s\S]*?id="lf-repeat"/);
  assert.doesNotMatch(js, /id="lf-owner"|id="lf-mood"/);
  // Dots only for days someone wrote an event, a one-off todo or a mood; daily todos never add one.
  assert.match(js, /\(x\.kind==='event'\|\|lifeOneOffNote\(x\)\)&&x\.state!=='cancelled'&&x\.date===key\)\.length/);
  assert.match(js, /const key=e\.calendar_undo_id\|\|e\.text\.trim\(\)/);
  assert.match(js, /lifeAutoRecordEnabled=d\.auto_record_enabled;lifeRevision\+\+/);
  assert.match(visual, /\.life-records\.life-overview\{display:grid;grid-template-columns:minmax\(0,1fr\)[^}]*width:100%;max-width:none/);
  assert.match(css, /\.life-detail\{[^}]*background:rgb\(var\(--veil-canvas-rgb\)\/var\(--view-alpha,var\(--window-alpha\)\)\)!important/);
  assert.match(css, /#life-view \.life-sticky\{padding:18px 0 8px;[^}]*font:15px\/1\.5/);
  assert.match(await read('screen-pop.css'), /border-radius: 12px; overflow: hidden/);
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
  assert.match(main, /async function showActivity\(\)[\s\S]*?await toggleChat\(\)[\s\S]*?detachedWindows\.get\('activity'\)[\s\S]*?restored\.focus\(\)/);
  assert.match(main, /async function showAppearance\(\)[\s\S]*?await toggleChat\(\)[\s\S]*?detachedWindows\.get\('more'\)[\s\S]*?restored\.focus\(\)/);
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
  const [html, js, css] = await Promise.all([read('chat.html'), read('chat.js'), read('desktop-visual-system.css')]);
  assert.match(html, /data-life-kind="all" class="active">总览/);
  assert.match(js, /className='calendar-today'.*?lifeDay=lifeToday\(\)/);
  assert.match(js, /className='life-agenda'/);
  assert.match(js, /calendar-day-number/);
  assert.match(js, /calendar-day-marker/);
  assert.match(js, /agenda-owner/);
  assert.match(css, /life-records\.life-overview\{display:grid;grid-template-columns:minmax\(0,1fr\)[^}]*width:100%;max-width:none[^}]*border:0;[^}]*background:transparent/);
  assert.match(css, /@container \(min-width:800px\)\{\.life-records\.life-overview\{grid-template-columns:minmax\(360px,460px\) minmax\(0,1fr\);gap:26px\}\}/);
  assert.match(css, /\.life-agenda\{[^}]*max-height:[^}]*overflow:auto[^}]*grid-template-columns:minmax\(0,1fr\)/);
  assert.match(css, /@container \(min-width:1120px\)\{\.life-agenda\{grid-template-columns:repeat\(2,minmax\(0,1fr\)\);grid-template-rows:auto 1fr;column-gap:28px\}/);
  assert.match(css, /\.life-agenda-row\{[^}]*border:0;border-radius:9px/);
  assert.match(css, /\.life-calendar-days button\{display:flex;[^}]*height:56px/);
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
  assert.match(js, /loadPendingApprovals/);
  assert.match(js, /if\(detachedView\)\{\$\('voice-style-toggle'\)\.hidden=\$\('voice-style-save'\)\.hidden=true/);
});

test('settings page has a workbench switch with folder picker, and the chat log shows no scrollbar', async () => {
  const [html, js, main, preload, css] = await Promise.all([read('chat.html'), read('chat.js'), read('main.cjs'), read('desktop-preload.cjs'), read('desktop-visual-system.css')]);
  assert.match(html, /id="workbench-card"[\s\S]*?id="workbench-on"[\s\S]*?id="workbench-off"[\s\S]*?id="workbench-add"/);
  assert.match(js, /api\('\/api\/workbench'/);
  assert.match(js, /window\.veilDesktop\.chooseFolder\(\)/);
  assert.match(preload, /chooseFolder: \(\) => ipcRenderer\.invoke\('chat:choose-folder'\)/);
  assert.match(main, /ipcMain\.handle\('chat:choose-folder'[\s\S]*?openDirectory/);
  assert.match(main, /url\.pathname === '\/api\/workbench'/);
  assert.match(main, /'\/api\/mcp', '\/api\/workbench'/);
  assert.match(css, /#log,\.page\{scrollbar-width:none\}/);
  assert.match(css, /#log::-webkit-scrollbar,\.page::-webkit-scrollbar\{display:none/);
});

test('every memory page action the renderer posts is allowed by the main process and served by Python', async () => {
  const [js, main, web] = await Promise.all([read('chat.js'), read('main.cjs'),
    fs.readFile(path.join(__dirname, '..', '..', 'veil', 'server', 'web_agent.py'), 'utf8')]);
  const allowed = [...main.match(/const MEMORY_POSTS = \[([^\]]*)\]/)[1].matchAll(/'([^']+)'/g)].map(m => m[1]);
  const served = [...web.match(/MEMORY_CHANGE_PATHS = \(([^)]*)\)/)[1].matchAll(/'([^']+)'/g)].map(m => m[1]);
  const posted = [...new Set([...js.matchAll(/api\('(\/api\/memory\/[a-z-]+)',\s*\{/g)].map(m => m[1]))];
  assert.ok(posted.includes('/api/memory/archived'));
  for (const route of posted) {
    assert.ok(allowed.includes(route), `${route} is not allowed by main.cjs`);
    assert.ok(served.includes(route), `${route} is not served by web_agent.py`);
  }
});

test('desktop allows the three memory settings routes served by Python', async () => {
  const [main, web] = await Promise.all([read('main.cjs'),
    fs.readFile(path.join(__dirname, '..', '..', 'veil', 'server', 'web_agent.py'), 'utf8')]);
  const allowed = [...main.match(/const MEMORY_POSTS = \[([^\]]*)\]/)[1].matchAll(/'([^']+)'/g)].map(m => m[1]);
  for (const route of ['/api/experience-memory', '/api/recall-judge', '/api/work-checkpoint']) {
    assert.ok(allowed.includes(route), `${route} is not allowed by main.cjs`);
    assert.match(web, new RegExp(`url\\.path == '${route.replaceAll('/', '\\/')}'`));
  }
});

test('life calendar shares records, shows two moods a day, and keeps daily todos in one fixed section (ticket 385)', async () => {
  const [html, js, css] = await Promise.all([read('chat.html'), read('chat.js'), read('desktop-visual-system.css')]);
  const emoji = await read('emoji-data.js');
  assert.match(html, /aria-label="只看谁写的"><button data-life-owner="all" aria-pressed="true"[^>]*>全部</);
  assert.match(html, /<script src="emoji-data.js"><\/script>\s*<script src="chat.js">/);
  assert.match(emoji, /^\/\/ Generated by scripts\/gen_emoji_data.py/);
  assert.ok(emoji.length > 30000, 'the full emoji list ships locally');
  assert.match(js, /ownerFilter=x=>lifeOwner==='all'\|\|lifeWriter\(x\)===lifeOwner/);
  assert.match(js, /calendar-day-line/);
  // Clicking a date only selects it; Lan's slot opens the panel, Peter's slot only explains.
  assert.match(js, /slot\.onclick=\(\)=>person==='Lan'\?openMoodPicker\(day,section\):lifeMoodHint/);
  assert.match(js, /saveMood\(day,on\?'':emoji,picker\)/);
  assert.match(js, /const MOOD_CATEGORIES=\[\['开心'/);
  assert.match(js, /更多 emoji/);
  assert.match(js, /veil-life-recent-emoji/);
  assert.match(js, /if\(lifePicker\)\{lifeRenderDeferred=true;return\}/);
  assert.match(js, /panel\.append\(agenda,lifeDailySection\(dailies,lifeDay,today\)\)/);
  assert.match(js, /note\.textContent='没有记录'/);
  assert.match(js, /line\.onclick=\(\)=>openLifeRecord\(e\.life_id\)/);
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
  assert.match(js, /state\.learned\.ongoing\.items\.filter\(isOpen\)/);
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
  assert.match(css, /\.msg\.user\.sticker-msg \.msg-sticker-caption\{[^}]*background:var\(--user\)/);
  assert.match(js, /if\(!stickerBubble\(d,text\)\)d\.innerHTML=render\(text\)/);
  assert.match(glass, /\.msg\.sticker-msg \.msg-sticker-caption\{background:color-mix/);
});

test('event memories distinguish unknown occurrence dates from save times (ticket 421)', async () => {
  const js = await read('chat.js');
  assert.match(js, /last_at_known===false\?'日期未知'/);
  assert.match(js, /stage\.at_known===true\?`发生 /);
  assert.match(js, /stage\.at_known===true\?`发生 [\s\S]*?:`日期未知（记于 \$\{strTime\(stage\.saved_at\|\|stage\.at\)\}）`/);
  assert.match(js, /story_pending\?'故事待整理':\(item\.dirty\?'投影待重试':''\)/);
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

// Ticket 432: the diagnostics page is its own read-only view; it must not grow a
// second copy of the activity/context pages and must never inject ledger text as HTML.
test('development diagnostics page reads only, labels unconfirmed links and copies a server report (ticket 432)', async () => {
  const [html, js, page, main, preload] = await Promise.all([
    read('chat.html'), read('chat.js'), read('diagnostics-page.js'), read('main.cjs'), read('desktop-preload.cjs')]);
  assert.match(html, /data-page-view="diagnostics"/);
  for (const id of ['diag-copy', 'diag-refresh', 'diag-modules', 'diag-config', 'diag-issues', 'diag-links', 'diag-detail'])
    assert.match(html, new RegExp('id="' + id + '"'), id);
  assert.match(html, /<script src="diagnostics-page\.js"><\/script>/);
  assert.ok(html.indexOf('chat.js') < html.indexOf('diagnostics-page.js'));
  assert.match(js, /\['chat','activity','context','instructions','memory','mcp','more','life','peter','diagnostics'\]/);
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
  assert.match(html, /id="diag-cost"/);
  assert.match(html, /id="diag-filters"/);
  assert.match(js, /function setPage\(name\)[\s\S]*if\(name==='diagnostics'&&window\.diagnosticsLoad\)window\.diagnosticsLoad\(\)/);
  assert.match(page, /'diag-hours'/);
  assert.match(page, /'diag-module'/);
  assert.match(page, /\/api\/diagnostics\/issues\?hours=/);
  assert.match(page, /&hours='\s*\+\s*encodeURIComponent\(copyHours\)/);
  assert.match(page, /\/api\/budget\/summary/);
  assert.match(page, /setPage\('brain-health'\)/);
  assert.match(page, /setPage\('workspace-budget'\)/);
  assert.match(page, /上游影响：/);
  assert.match(page, /自动恢复/);
  assert.match(page, /待人工/);
});

test('model settings UI supports relay model fetching and custom capabilities (M1)', async () => {
  const [html, js, main, redesign] = await Promise.all([read('chat.html'), read('chat.js'), read('main.cjs'), read('desktop-redesign.css')]);
  assert.match(html, /id="endpoint-fetch"/);
  assert.match(html, /id="model-fetch-btn"/);
  assert.match(html, /id="model-fetch-filter"/);
  assert.match(html, /id="model-reasoning-field"/);
  assert.match(html, /id="model-modalities"/);
  assert.match(js, /\/api\/models\/fetch/);
  assert.match(js, /window\.syncModelsView=/);
  assert.match(main, /'\/api\/models\/fetch'/);
  assert.match(redesign, /\.setting-hint:not\(\.models-error\):not\(\[role="status"\]\)/);
});

