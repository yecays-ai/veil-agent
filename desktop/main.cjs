'use strict';
const { app, BrowserWindow, ipcMain, dialog, screen, shell, clipboard, Notification, Tray, Menu, nativeImage } = require('electron');
const path = require('node:path');
const fs = require('node:fs/promises');
const { randomUUID } = require('node:crypto');
const { spawn } = require('node:child_process');
const { createInterface } = require('node:readline');
const { pathToFileURL } = require('node:url');
const { connect, validRoot, readEndpoint } = require('./backend.cjs');

function characterName(){return agentEndpoint?.character_name||agentEndpoint?.name||'角色'}
function publishIdentity(){tray?.setToolTip('VEIL · '+characterName())}
let chat, tray, connecting = false, quitting = false, agentEndpoint, saveTimer, saveChain = Promise.resolve();
const detachedWindows = new Map(), mergingViews = new Set();
const screenPopWindows = new Map(), screenPopInFlight = new Set();
let screenPopPollTimer = null, screenPopPolling = false, quitFlushStarted = false, lastEndpointRetry = 0;
const VIEW_NAMES = new Set([
  'chat', 'peter', 'activity', 'context', 'memory', 'life', 'mcp', 'more', 'bookkeeping', 'me', 'my-profile',
  'brain-home', 'brain-health', 'brain-recall', 'brain-cognition', 'workspace-events',
  'diagnostics', 'instructions',
]);
const settings = { theme: 'light', visualTheme: 'rose' };
const chatURL = pathToFileURL(path.join(__dirname, 'ui/dist/index.html')).href;
const bookkeepingURL = pathToFileURL(path.join(__dirname, 'bookkeeping/dist/index.html')).href;
const screenPopURL = pathToFileURL(path.join(__dirname, 'screen-pop.html')).href;
const viewURL = view => `${chatURL}?view=${view}&detached=1`;
function isChatMediaAllowed(contents, permission, details, currentChat = chat) {
  const detached = detachedWindows.get('chat');
  const match = (win, url) => win && !win.isDestroyed() && contents === win.webContents && details?.requestingUrl === url;
  return Boolean(permission === 'media' && (match(currentChat, chatURL) || match(detached, viewURL('chat'))));
}
function canRequestChatMedia(contents, permission, details, currentChat = chat) {
  return isChatMediaAllowed(contents, permission, details, currentChat) &&
    Array.isArray(details?.mediaTypes) && details.mediaTypes.length === 1 && details.mediaTypes[0] === 'audio';
}
function canCheckChatMedia(contents, permission, details, currentChat = chat) {
  return isChatMediaAllowed(contents, permission, details, currentChat) &&
    details?.mediaType === 'audio' && details?.isMainFrame === true;
}
const runtimeDataPath = process.env.VEIL_DESKTOP_DATA || (app.isPackaged
  ? path.join(app.getPath('appData'), 'VEIL Desktop')
  : path.join(__dirname, '.runtime-data'));
app.setPath('userData', runtimeDataPath);
app.setPath('sessionData', path.join(runtimeDataPath, 'session-data'));
const settingsPath = () => path.join(app.getPath('userData'), 'desktop.json');
function agentRoot() { return settings.root || process.env.VEIL_AGENT_ROOT || ''; }

async function save() {
  const write = saveChain.then(async () => {
    await fs.mkdir(app.getPath('userData'), { recursive: true });
    await fs.writeFile(settingsPath(), JSON.stringify(settings), 'utf8');
  });
  saveChain = write.catch(() => {});
  return write;
}
function saveSoon() {
  clearTimeout(saveTimer);
  saveTimer = setTimeout(() => save().catch(() => {}), 180);
}
function safeContents(win, allowed) {
  win.webContents.setWindowOpenHandler(() => ({ action: 'deny' }));
  win.webContents.on('will-navigate', (event, url) => { if (!allowed(url)) event.preventDefault(); });
  win.webContents.on('will-redirect', (event, url) => { if (!allowed(url)) event.preventDefault(); });
  win.webContents.on('will-attach-webview', event => event.preventDefault());
}
function secureChatWindow(win, entry, bookkeeping) {
  safeContents(win, url => url === entry);
  win.webContents.on('will-frame-navigate', event => {
    try {
      const target = new URL(event.url);
      if (event.isMainFrame ? target.href !== entry : !bookkeeping || target.origin !== 'null' || target.href.split('?')[0] !== bookkeepingURL) event.preventDefault();
    } catch { event.preventDefault(); }
  });
  for (const event of ['maximize', 'unmaximize', 'restore']) win.on(event, () => {
    if (!win.isDestroyed()) win.webContents.send('window:maximized', win.isMaximized());
  });
}
function workAreaAt(x, y) { return screen.getDisplayNearestPoint({ x, y }).workArea; }
function clampPosition(x, y, width, height, area) {
  return { x: Math.round(Math.max(area.x, Math.min(x, area.x + area.width - width))),
    y: Math.round(Math.max(area.y, Math.min(y, area.y + area.height - height))) };
}
function detachedViewNames() {
  return [...detachedWindows].filter(([, win]) => win && !win.isDestroyed()).map(([view]) => view);
}
function notifyDetachedViews() {
  const views = detachedViewNames();
  for (const win of [chat, ...detachedWindows.values()]) if (win && !win.isDestroyed() && !win.webContents.isLoading())
    win.webContents.send('view:states', views);
}
function restoredWindowBounds(saved, fallback, minimum) {
  const restored = saved && ['x', 'y', 'width', 'height'].every(key => Number.isFinite(saved[key]));
  const bounds = restored ? { ...saved, width: Math.max(minimum.width, Math.round(saved.width)),
    height: Math.max(minimum.height, Math.round(saved.height)) } : { ...fallback };
  const area = workAreaAt(bounds.x || 0, bounds.y || 0);
  bounds.width = Math.min(bounds.width, area.width); bounds.height = Math.min(bounds.height, area.height);
  return { restored, bounds: { ...clampPosition(bounds.x ?? area.x, bounds.y ?? area.y, bounds.width, bounds.height, area),
    width: bounds.width, height: bounds.height } };
}
async function createDetachedWindow(view, point) {
  if (!VIEW_NAMES.has(view)) return false;
  const existing = detachedWindows.get(view);
  if (existing && !existing.isDestroyed()) { existing.showInactive(); return true; }
  if (!agentEndpoint) return false;
  const fallbackSize = view === 'chat' ? { width: 420, height: 680 } : view === 'life' ? { width: 980, height: 700 } : { width: 460, height: 680 };
  const fallback = { x: Number.isFinite(point?.x) ? Math.round(point.x - 170) : 80,
    y: Number.isFinite(point?.y) ? Math.round(point.y - 35) : 80, ...fallbackSize };
  const saved = settings.detachedBounds?.[view];
  const restored = restoredWindowBounds(saved, fallback, { width: 340, height: 420 });
  const pinned = settings.detachedPinned?.[view] !== false;
  const current = new BrowserWindow({ ...restored.bounds, minWidth: view === 'life' ? 520 : 340, minHeight: 420, frame: false,
    transparent: true, backgroundColor: '#00000000', resizable: true, hasShadow: true,
    alwaysOnTop: pinned, skipTaskbar: true, title: `${characterName()} · ${view}`, show: false,
    webPreferences: { preload: path.join(__dirname, 'desktop-preload.cjs'), contextIsolation: true,
      nodeIntegration: false, sandbox: true } });
  detachedWindows.set(view, current); secureChatWindow(current, viewURL(view), ['bookkeeping', 'me'].includes(view));
  const rememberBounds = () => { settings.detachedBounds ||= {}; settings.detachedBounds[view] = current.getBounds(); saveSoon(); };
  current.on('move', rememberBounds); current.on('resize', rememberBounds);
  current.on('closed', () => {
    if (detachedWindows.get(view) === current) detachedWindows.delete(view);
    if (!quitting && !mergingViews.has(view)) {
      settings.detachedViews = (settings.detachedViews || []).filter(item => item !== view); saveSoon(); notifyDetachedViews();
    }
  });
  await current.loadURL(viewURL(view)); settings.detachedViews = [...new Set([...(settings.detachedViews || []), view])];
  rememberBounds(); current.showInactive(); notifyDetachedViews(); return true;
}
async function mergeDetachedWindow(view) {
  if (!VIEW_NAMES.has(view)) return false;
  settings.detachedViews = (settings.detachedViews || []).filter(item => item !== view); mergingViews.add(view);
  try { const win = detachedWindows.get(view); if (win && !win.isDestroyed()) win.destroy(); }
  finally { mergingViews.delete(view); await save().catch(() => {}); }
  notifyDetachedViews();
  if (chat && !chat.isDestroyed()) {
    chat.show(); chat.webContents.send(view === 'activity' ? 'desktop:show-activity' : view === 'more' ? 'desktop:show-settings' : 'desktop:show-view', view);
  }
  return true;
}
async function selectRoot() {
  const choice = await dialog.showOpenDialog({ title: '选择已有的 VEIL Agent 文件夹（包含 veil/ 和 .venv）', properties: ['openDirectory'] });
  if (choice.canceled) return null;
  if (!await validRoot(choice.filePaths[0])) throw new Error('此文件夹尚未安装 Agent。请先在原 Agent 文件夹运行 setup.bat。');
  settings.root = choice.filePaths[0]; await save().catch(() => {}); return settings.root;
}
async function showChat() {
  if (chat && !chat.isDestroyed()) { if (chat.isMinimized()) chat.restore(); chat.show(); chat.focus(); return; }
  if (connecting) return; connecting = true;
  try {
    let root = agentRoot();
    const adjacent = adjacentAgentRoot();
    if (!root && await validRoot(adjacent)) { root = adjacent; settings.root = root; await save().catch(() => {}); }
    if (!root) root = await selectRoot(); if (!root) return;
    agentEndpoint = await connect(root); if (quitting) return;
    publishIdentity(); refreshTrayMenu();
    const restored = settings.chatBounds && ['x', 'y', 'width', 'height'].every(key => Number.isFinite(settings.chatBounds[key]));
    const anchor = restored ? settings.chatBounds : screen.getCursorScreenPoint();
    const area = workAreaAt(anchor.x ?? 0, anchor.y ?? 0);
    const minimum = { width: Math.min(1180, area.width), height: Math.min(760, area.height) };
    const requested = restored ? settings.chatBounds : { x: area.x, y: area.y, width: 1440, height: 900 };
    const chatWidth = Math.min(area.width, Math.max(minimum.width, Math.round(requested.width)));
    const chatHeight = Math.min(area.height, Math.max(minimum.height, Math.round(requested.height)));
    const chatBounds = { ...clampPosition(requested.x ?? area.x, requested.y ?? area.y, chatWidth, chatHeight, area), width: chatWidth, height: chatHeight };
    chat = new BrowserWindow({ ...chatBounds, minWidth: minimum.width, minHeight: minimum.height,
      frame: false, backgroundColor: '#f5f0e8', resizable: true,
      hasShadow: true, alwaysOnTop: false, skipTaskbar: false,
      title: ('VEIL · '+characterName()), show: false,
      webPreferences: { preload: path.join(__dirname, 'desktop-preload.cjs'),
        contextIsolation: true, nodeIntegration: false, sandbox: true } });
    const current = chat; secureChatWindow(current, chatURL, true);
    current.on('close', event => { if (!quitting) { event.preventDefault(); current.minimize(); } });
    current.on('closed', () => { if (chat === current) chat = null; });
    await current.loadURL(chatURL);
    settings.chatBounds = current.getBounds(); saveSoon();
    const rememberBounds = () => { if (!current.isMinimized()) { settings.chatBounds = current.getNormalBounds(); saveSoon(); } };
    current.on('move', rememberBounds);
    current.on('resize', rememberBounds);
    if (!quitting) { current.show(); current.focus(); }
    notifyDetachedViews();
    for (const view of (Array.isArray(settings.detachedViews) ? settings.detachedViews : []).filter(view => VIEW_NAMES.has(view)))
      await createDetachedWindow(view);
  } catch (error) {
    if (chat && !chat.isDestroyed()) chat.destroy();
    dialog.showErrorBox('VEIL · 暂时无法聊天', error.message);
  } finally { connecting = false; }
}
async function showDesktopView(view, channel) {
  const detached = detachedWindows.get(view);
  if (detached && !detached.isDestroyed()) { detached.show(); detached.focus(); return; }
  await showChat();
  const restored = detachedWindows.get(view);
  if (restored && !restored.isDestroyed()) { restored.show(); restored.focus(); return; }
  if (chat && !chat.isDestroyed()) chat.webContents.send(channel);
}
const showActivity = () => showDesktopView('activity', 'desktop:show-activity');
async function openApprovals() {
  if (!chat || chat.isDestroyed()) await showChat();
  const detached = detachedWindows.get('chat');
  const win = detached && !detached.isDestroyed() ? detached : chat;
  if (!win || win.isDestroyed()) return false;
  if (win.isMinimized()) win.restore();
  win.show(); win.focus();
  win.webContents.send('desktop:open-approvals');
  return true;
}
function notifyApproval(item) {
  // Only when the user is not already looking at this window: never steal her current window.
  if (!chat || chat.isDestroyed() || chat.isFocused() || !Notification.isSupported()) return false;
  const body = item && item.amount_cny
    ? '预算申请 ¥' + String(item.amount_cny)
    : String((item && item.prompt) || (characterName()+' 想请你决定一件事'));
  const note = new Notification({ title: (characterName()+' 想请你决定'), body: body.slice(0, 160), silent: true });
  note.on('click', openApprovals);
  note.show();
  return true;
}
const showAppearance = () => showDesktopView('more', 'desktop:show-settings');
async function reconnectChat(event) {
  if (event && !(fromChat(event) || detachedViewFromEvent(event) === 'chat')) return false;
  if (connecting) return false;
  if (chat && !chat.isDestroyed()) chat.destroy();
  chat = null;
  agentEndpoint = null;
  await showChat();
  return !!chat && !chat.isDestroyed();
}
async function endpointRequest(pathname, method = 'GET', body, voiceWake = false) {
  if (!agentEndpoint) throw new Error('Agent 尚未连接。');
  const token = new URL(agentEndpoint.url).searchParams.get('t');
  const response = await fetch(`${agentEndpoint.origin}${pathname}`, { method, headers: {
    'X-Token': token, ...(body ? { 'Content-Type': 'application/json' } : {}),
    ...(voiceWake ? { 'Origin': agentEndpoint.origin, 'X-Veil-Voice-Wake': '1' } : {})
  }, body: body ? JSON.stringify(body) : undefined, redirect: 'error', signal: AbortSignal.timeout(5000) });
  const data = await response.json().catch(() => ({})); if (!response.ok) { const error = new Error(data.error || '请求失败'); error.status = response.status; throw error; } return data;
}
function screenPopWindow(bounds, type, name) {
  const win = new BrowserWindow({ ...bounds, frame: false, transparent: true,
    backgroundColor: '#00000000', resizable: false, movable: false,
    minimizable: false, maximizable: false, hasShadow: false,
    alwaysOnTop: true, skipTaskbar: true, focusable: type === 'popup',
    fullscreenable: false, show: false, title: name || (characterName()),
    webPreferences: { preload: path.join(__dirname, 'screen-pop-preload.cjs'),
      contextIsolation: true, nodeIntegration: false, sandbox: true } });
  safeContents(win, url => url === screenPopURL);
  win.setAlwaysOnTop(true, 'screen-saver');
  win.setVisibleOnAllWorkspaces(true, { visibleOnFullScreen: true });
  if (type === 'danmaku') win.setIgnoreMouseEvents(true, { forward: true });
  return win;
}
async function postScreenPopEvent(record, event, item, total) {
  const body = { id: record.id, event };
  if (event === 'shown') Object.assign(body, { style: record.type, total });
  else body.item = item;
  for (let attempt = 0; attempt < 3; attempt++) {
    try { await endpointRequest('/api/screen-pop/event', 'POST', body); return true; }
    catch (error) {
      // The agent no longer knows this pop (for example after a restart): stop retrying.
      if (error?.status === 400 || error?.status === 409) return 'rejected';
      if (attempt < 2) await new Promise(resolve => setTimeout(resolve, 150 * (2 ** attempt)));
    }
  }
  return false;
}
function forgetScreenPop(record) {
  if (screenPopWindows.get(record.id) === record) screenPopWindows.delete(record.id);
}
function suppressAndCloseScreenPop(record) {
  record.suppress = true;
  for (const item of record.windows) if (!item.window.isDestroyed()) item.window.destroy();
  forgetScreenPop(record);
}
function screenPopWindowClosed(record, index) {
  if (record.suppress || !record.acknowledged || record.type !== 'popup' || record.dismissed.has(index)) return;
  if (record.dismissalInFlight.has(index)) return;
  record.dismissalInFlight.add(index);
  void postScreenPopEvent(record, 'dismissed', index).then(ok => {
    if (ok) {
      record.dismissed.add(index);
      if (record.dismissed.size >= record.total) forgetScreenPop(record);
    } else if (!record.suppress && !quitting) {
      setTimeout(() => screenPopWindowClosed(record, index), 1000);
    }
  }).finally(() => record.dismissalInFlight.delete(index));
}
async function prepareScreenPopWindow(record, win, payload, index) {
  const item = { window: win, index, readyResolve: null };
  item.ready = new Promise((resolve, reject) => {
    const timeout = setTimeout(() => reject(new Error('screen-pop renderer did not become ready')), 5000);
    item.readyResolve = () => { clearTimeout(timeout); resolve(); };
    win.once('closed', () => { clearTimeout(timeout); reject(new Error('screen-pop window closed before rendering')); });
  });
  record.windows.push(item);
  win.on('closed', () => screenPopWindowClosed(record, index));
  await win.loadURL(screenPopURL);
  win.webContents.send('screen-pop:payload', { ...payload, type: record.type });
  await item.ready;
}
async function showScreenPop(popId) {
  if (screenPopInFlight.has(popId)) return;
  screenPopInFlight.add(popId);
  let record;
  try {
    const claimed = await endpointRequest('/api/screen-pop/claim', 'POST', { id: popId });
    const command = claimed?.command;
    if (!command || command.id !== popId || typeof command.text !== 'string' ||
        command.text.length < 1 || command.text.length > 500 || Buffer.byteLength(command.text, 'utf8') > 2000 ||
        !['popup', 'danmaku'].includes(command.style) ||
        typeof command.name !== 'string' || command.name.length > 100 ||
        !/^#[0-9a-f]{6}$/i.test(command.color || '') ||
        !['scroll', 'fade', 'bounce'].includes(command.animation) ||
        !['top', 'center', 'bottom'].includes(command.position) ||
        !Number.isInteger(command.duration) || command.duration < 1 || command.duration > 20) return;
    if (command.style === 'popup' && (!Number.isInteger(command.count) || command.count < 1 || command.count > 10)) return;
    if (process.platform !== 'win32') return;
    record = { id: popId, type: command.style, total: command.style === 'popup' ? command.count : 0,
      windows: [], dismissed: new Set(), dismissalInFlight: new Set(),
      finished: new Set(), finishedInFlight: new Set(), acknowledged: false, suppress: false };
    screenPopWindows.set(popId, record);
    if (command.style === 'popup') {
      const area = screen.getPrimaryDisplay().workArea;
      const width = Math.min(520, area.width), height = Math.min(270, area.height);
      const step = 24, firstX = area.x + Math.floor((area.width - width - step * (command.count - 1)) / 2);
      const firstY = area.y + Math.floor((area.height - height - step * (command.count - 1)) / 2);
      const wins = Array.from({ length: command.count }, (_, index) => {
        const x = Math.max(area.x, Math.min(firstX + step * index, area.x + area.width - width));
        const y = Math.max(area.y, Math.min(firstY + step * index, area.y + area.height - height));
        return { index: index + 1, window: screenPopWindow({ x, y, width, height }, 'popup', command.name) };
      });
      await Promise.all(wins.map(item => prepareScreenPopWindow(record, item.window, command, item.index)));
      for (const item of record.windows) item.window.showInactive();
      if (await postScreenPopEvent(record, 'shown', undefined, record.total) !== true) {
        suppressAndCloseScreenPop(record); return;
      }
      record.acknowledged = true;
      for (const item of record.windows) item.window.webContents.send('screen-pop:start');
      return;
    }
    const displays = screen.getAllDisplays();
    if (!displays.length || displays.length > 32) { suppressAndCloseScreenPop(record); return; }
    record.total = displays.length;
    const wins = displays.map((display, index) => ({
      index: index + 1,
      window: screenPopWindow(display.bounds, 'danmaku', command.name),
    }));
    await Promise.all(wins.map(item => prepareScreenPopWindow(record, item.window, command, item.index)));
    for (const item of record.windows) item.window.showInactive();
    if (await postScreenPopEvent(record, 'shown', undefined, record.total) !== true) {
      suppressAndCloseScreenPop(record); return;
    }
    record.acknowledged = true;
    for (const item of record.windows) item.window.webContents.send('screen-pop:start');
  } catch {
    if (record) suppressAndCloseScreenPop(record);
  } finally {
    screenPopInFlight.delete(popId);
  }
}
function screenPopRecordFor(event) {
  for (const record of screenPopWindows.values()) {
    for (const item of record.windows) {
      if (item.window && !item.window.isDestroyed() && item.window.webContents === event.sender &&
          event.senderFrame?.url === screenPopURL) return { record, item };
    }
  }
  return null;
}
ipcMain.on('screen-pop:dismiss', event => {
  const found = screenPopRecordFor(event);
  if (found?.record.type === 'popup' && found.record.acknowledged) found.item.window.close();
});
ipcMain.on('screen-pop:ready', event => {
  const found = screenPopRecordFor(event);
  if (found?.item.readyResolve) {
    const resolve = found.item.readyResolve;
    found.item.readyResolve = null;
    resolve();
  }
});
function recordScreenPopFinished(record, item) {
  if (record.suppress || record.finished.has(item.index) || record.finishedInFlight.has(item.index)) return;
  record.finishedInFlight.add(item.index);
  void postScreenPopEvent(record, 'finished', item.index).then(ok => {
    if (ok) {
      record.finished.add(item.index);
      if (!item.window.isDestroyed()) item.window.close();
      if (record.finished.size >= record.total) forgetScreenPop(record);
    } else if (!record.suppress && !quitting) {
      setTimeout(() => recordScreenPopFinished(record, item), 1000);
    }
  }).finally(() => record.finishedInFlight.delete(item.index));
}
ipcMain.on('screen-pop:finished', event => {
  const found = screenPopRecordFor(event);
  if (!found || found.record.type !== 'danmaku' || !found.record.acknowledged ||
      found.record.finished.has(found.item.index)) return;
  recordScreenPopFinished(found.record, found.item);
});
function adjacentAgentRoot() {
  return app.isPackaged
    ? path.resolve(path.dirname(process.execPath), '..', '..', '..', 'veil-agent')
    : path.resolve(__dirname, '..', 'veil-agent');
}
async function discoverRunningAgentForScreenPop(replace = false) {
  const previous = agentEndpoint;
  if (quitting || (previous && !replace)) return false;
  const root = agentRoot() || adjacentAgentRoot();
  if (!await validRoot(root)) return false;
  const endpoint = await readEndpoint(root, { requireReady: false });
  if (!endpoint || quitting || previous !== agentEndpoint || endpoint.url === previous?.url) return false;
  // 服务重启后端口/token 会更新；必须重读文件，不能继续用旧地址。
  agentEndpoint = endpoint;
  publishIdentity();
  return true;
}
async function pollScreenPop() {
  if (screenPopPolling || quitting) return;
  screenPopPolling = true;
  try {
    if (!agentEndpoint) {
      if (Date.now() - lastEndpointRetry < 3000) return;
      lastEndpointRetry = Date.now();
      await discoverRunningAgentForScreenPop();
    }
    if (!agentEndpoint) return;
    const result = await endpointRequest('/api/screen-pop/next');
    for (const command of Array.isArray(result.commands) ? result.commands : []) {
      if (command && typeof command.id === 'string') void showScreenPop(command.id);
    }
  } catch (error) {
    if (agentEndpoint && [undefined, 401, 403].includes(error?.status) && Date.now() - lastEndpointRetry > 3000) {
      lastEndpointRetry = Date.now();
      await discoverRunningAgentForScreenPop(true);
    }
  } finally { screenPopPolling = false; }
}
function startScreenPopPolling() {
  if (screenPopPollTimer) clearInterval(screenPopPollTimer);
  screenPopPollTimer = setInterval(() => { void pollScreenPop(); }, 500);
  void pollScreenPop();
}
async function flushScreenPopWindows() {
  const records = [...screenPopWindows.values()];
  await Promise.all(records.map(async record => {
    if (record.type === 'popup' && record.acknowledged) {
      await Promise.all(record.windows.filter(item => !record.dismissed.has(item.index)).map(async item => {
        if (await postScreenPopEvent(record, 'dismissed', item.index)) record.dismissed.add(item.index);
      }));
    }
    suppressAndCloseScreenPop(record);
  }));
}
const fromChat = event => chat && !chat.isDestroyed() && event.sender === chat.webContents && event.senderFrame === chat.webContents.mainFrame && event.senderFrame?.url === chatURL;
function detachedViewFromEvent(event) {
  for (const [view, win] of detachedWindows) if (win && !win.isDestroyed() && event.sender === win.webContents && event.senderFrame === win.webContents.mainFrame && event.senderFrame?.url === viewURL(view)) return view;
  return null;
}
const fromChatPage = event => fromChat(event) || detachedViewFromEvent(event) !== null;
// Memory page actions the renderer may post (ticket 363 added versions, archive, lock and seen).
const MEMORY_POSTS = ['/api/memory/edit', '/api/memory/delete', '/api/memory/versions', '/api/memory/restore-version',
  '/api/memory/archive', '/api/memory/unarchive', '/api/memory/lock', '/api/memory/seen',
  '/api/memory/event/split', '/api/memory/event/move', '/api/work-checkpoint'];
const BRAIN_VIEWS = ['brain-home', 'brain-health', 'brain-recall', 'brain-cognition', 'workspace-events'];
const CONFIG_VIEWS = ['diagnostics', 'instructions'];
const noQuery = (_params, keys) => keys.length === 0;
const onlyKeys = (...allowed) => (_params, keys) => keys.every(key => allowed.includes(key));
const optional = (params, key, pattern) => !params.has(key) || pattern.test(params.get(key));
const itemId = /^[A-Za-z0-9_-]{1,80}$/;
const SNAPSHOT_VIEWS = ['context', ...BRAIN_VIEWS, ...CONFIG_VIEWS];
const EVENT_VIEWS = ['activity', 'context', 'mcp', 'memory', 'life', 'more', 'peter', 'bookkeeping', 'me', 'my-profile', ...BRAIN_VIEWS, ...CONFIG_VIEWS];
const SETTINGS_VIEWS = ['more', ...CONFIG_VIEWS];
const MAIN_ONLY = [];
// Each path declares its query contract and where detached renderers may reach it.
const CHAT_GET = new Map([
  ['/api/events', [(p, keys) => {
    const order = keys.join(',');
    return /^[0-9]+$/.test(p.get('after')) && (order === 'after' ||
      (order === 'after,compact' && p.get('compact') === '1') ||
      (order === 'after,context' && ['none', 'voice'].includes(p.get('context'))));
  }, EVENT_VIEWS]],
  ['/api/health', [noQuery, MAIN_ONLY]],
  ['/api/life', [noQuery, ['life']]],
  ['/api/wallet', [noQuery, ['bookkeeping', 'me']]],
  ['/api/bookkeeping', [noQuery, ['bookkeeping', 'me']]],
  ['/api/stickers', [noQuery, MAIN_ONLY]],
  ['/api/windows-apps', [noQuery, SETTINGS_VIEWS]],
  ['/api/peter-page', [(params, keys) => noQuery(params, keys)
    || (keys.length === 1 && params.get('view') === 'cognition'),
    params => params.has('view') ? BRAIN_VIEWS : ['peter', 'my-profile', ...BRAIN_VIEWS]]],
  ['/api/peter-page/versions', [noQuery, ['peter', 'my-profile', ...BRAIN_VIEWS]]],
  ['/api/pending-approvals', [noQuery, ['activity', ...CONFIG_VIEWS]]],
  ['/api/chat/together', [noQuery, ['life']]],
  ['/api/chat/search', [(p, keys) => onlyKeys('q', 'id', 'offset', 'day', 'favorites', 'favorite_owner', 'kind', 'sender')(p, keys)
    && optional(p, 'kind', /^(all|media|files|links|keepsakes)$/) && optional(p, 'sender', /^(user|assistant)$/), MAIN_ONLY]],
  ['/api/memory/events', [noQuery, ['memory', ...BRAIN_VIEWS]]],
  ['/api/memory/event', [(p, keys) => keys.length === 1 && keys[0] === 'id' && itemId.test(p.get('id') || ''), ['memory', ...BRAIN_VIEWS]]],
  ['/api/config/overview', [noQuery, SETTINGS_VIEWS]],
  ['/api/budget/summary', [noQuery, [...SETTINGS_VIEWS, 'bookkeeping', 'me']]],
  ['/api/brain/overview', [noQuery, ['memory', ...BRAIN_VIEWS]]],
  ['/api/brain/consolidation', [(p, keys) => onlyKeys('limit', 'experience_page', 'experience_limit')(p, keys)
    && optional(p, 'limit', /^[0-9]{1,2}$/) && optional(p, 'experience_page', /^[0-9]{1,4}$/)
    && optional(p, 'experience_limit', /^[0-9]{1,3}$/), BRAIN_VIEWS]],
  ['/api/memory/library', [(p, keys) => (keys.length === 1 && keys[0] === 'id' && /^[A-Za-z0-9_-]{1,100}$/.test(p.get('id') || '')) || onlyKeys('q', 'status', 'kind', 'source', 'sort', 'limit', 'offset')(p, keys)
    && (p.get('q') || '').length <= 200 && optional(p, 'limit', /^[0-9]{1,3}$/) && optional(p, 'offset', /^[0-9]{1,6}$/), ['memory', ...BRAIN_VIEWS]]],
  ['/api/brain/growth', [onlyKeys('range', 'from_date', 'to_date'), BRAIN_VIEWS]],
  ['/api/brain/day-changes', [onlyKeys('date'), BRAIN_VIEWS]],
  ['/api/brain/growth-report', [onlyKeys('from_date', 'to_date', 'include_content', 'include_health', 'format'), BRAIN_VIEWS]],
  ['/api/brain/recall-turns', [onlyKeys('page', 'limit', 'date', 'purpose', 'model', 'status'), BRAIN_VIEWS]],
  ['/api/brain/recall-report', [onlyKeys('request_id'), BRAIN_VIEWS]],
  ['/api/brain/health', [(p, keys) => onlyKeys('from', 'to', 'format')(p, keys)
    && ['from', 'to'].every(key => optional(p, key, /^[0-9]{4}-[0-9]{2}-[0-9]{2}$|^$/))
    && optional(p, 'format', /^markdown$/), BRAIN_VIEWS]],
  ['/api/brain/health/export', [(p, keys) => onlyKeys('format')(p, keys)
    && (!p.has('format') || ['markdown', 'json'].includes(p.get('format'))), BRAIN_VIEWS]],
  ['/api/instructions', [noQuery, CONFIG_VIEWS]],
  ['/api/request-snapshots', [(p, keys) => keys.length <= 1 && onlyKeys('limit')(p, keys)
    && optional(p, 'limit', /^[0-9]{1,2}$/), SNAPSHOT_VIEWS]],
  ['/api/request-snapshot', [(p, keys) => keys.length === 1 && ['id', 'message_id'].includes(keys[0])
    && itemId.test(p.get(keys[0]) || ''), SNAPSHOT_VIEWS]],
  ['/api/diagnostics/overview', [(p, keys) => noQuery(p, keys) || (keys.length === 1 && p.get('failures') === '1'),
    [...BRAIN_VIEWS, ...CONFIG_VIEWS]]],
  ['/api/diagnostics/memory-review', [noQuery, ['diagnostics', 'brain-health']]],
  ['/api/diagnostics/issues', [(p, keys) => onlyKeys('hours', 'module', 'limit', 'failures')(p, keys)
    && p.getAll('failures').length <= 1 && optional(p, 'failures', /^1$/)
    && optional(p, 'hours', /^[0-9]{1,3}$/) && optional(p, 'module', /^[a-z_]{1,24}$/)
    && optional(p, 'limit', /^[0-9]{1,3}$/), [...BRAIN_VIEWS, ...CONFIG_VIEWS]]],
  ['/api/diagnostics/trace', [(p, keys) => keys.length === 1 && ['request_id', 'run_id', 'call_id'].includes(keys[0])
    && /^[A-Za-z0-9_:.+-]{1,120}$/.test(p.get(keys[0]) || ''), [...BRAIN_VIEWS, ...CONFIG_VIEWS]]],
  ['/api/diagnostics/report', [(p, keys) => onlyKeys('scope', 'id', 'hours', 'failures')(p, keys)
    && (!p.has('failures') || (p.getAll('failures').length === 1 && p.get('failures') === '1'))
    && (p.get('scope') === 'overview' ? !p.has('id') : p.get('scope') === 'issue' && /^[A-Za-z0-9_.-]{1,120}$/.test(p.get('id') || ''))
    && optional(p, 'hours', /^[0-9]{1,3}$/), [...BRAIN_VIEWS, ...CONFIG_VIEWS]]],
  ['/api/mcp', [(p, keys) => noQuery(p, keys) || (keys.length === 1 && keys[0] === 'retry' && p.get('retry') === '1'),
    p => p.has('retry') ? ['mcp'] : ['mcp', ...CONFIG_VIEWS]]],
  ['/api/memory/read', [(p, keys) => keys.includes('id') && keys.length === new Set(keys).size
    && onlyKeys('id', 'offset', 'version')(p, keys) && /^[A-Za-z0-9_-]{1,100}$/.test(p.get('id') || '')
    && optional(p, 'offset', /^[0-9]{1,8}$/) && optional(p, 'version', /^[a-f0-9]{64}$/), ['memory', ...BRAIN_VIEWS]]],
]);
const posts = (paths, views) => paths.map(path => [path, views]);
const CHAT_POST = new Map([
  ...posts(['/api/send', '/api/media', '/api/voice', '/api/voice/retry', '/api/approve', '/api/message/action',
    '/api/chat/translate', '/api/chat/together', '/api/stop', '/api/composing', '/api/request-reply',
    '/api/stickers', '/api/stickers/upload', '/api/voice-style'], MAIN_ONLY),
  ...posts(['/api/activity', '/api/glance', '/api/quiet-hours'], ['activity']),
  ...posts(MEMORY_POSTS, ['memory', ...BRAIN_VIEWS]),
  ...posts(['/api/diagnostics/memory-review'], ['diagnostics', 'brain-health']),
  ...posts(['/api/models/use', '/api/models/fetch', '/api/windows-apps'], SETTINGS_VIEWS),
  ...posts(['/api/models', '/api/budget/category'], [...SETTINGS_VIEWS, 'bookkeeping', 'me']),
  ...posts(['/api/exit'], ['more']),
  ...posts(['/api/experience-memory'], ['memory', ...BRAIN_VIEWS, ...SETTINGS_VIEWS, 'bookkeeping', 'me']),
  ...posts(['/api/pending-approvals'], ['activity', ...CONFIG_VIEWS]),
  ...posts(['/api/instructions'], CONFIG_VIEWS),
  ...posts(['/api/mcp'], ['mcp', ...CONFIG_VIEWS]),
  ...posts(['/api/life'], ['life']),
  ...posts(['/api/wallet', '/api/bookkeeping'], ['bookkeeping', 'me']),
  ...posts(['/api/peter-page'], ['peter', 'my-profile', ...BRAIN_VIEWS]),
  ...posts(['/api/brain/health/scan', '/api/brain/health/settings', '/api/brain/layer-toggle', '/api/brain/consolidation/run'], BRAIN_VIEWS),
  ...posts(['/api/brain/consolidation/settings'], [...BRAIN_VIEWS, ...SETTINGS_VIEWS, 'bookkeeping', 'me']),
]);
function allowedChatRequest(pathname, method, detachedView, body) {
  const allChat = !detachedView || detachedView === 'chat';
  if (method === 'POST') {
    if (['peter', 'my-profile'].includes(detachedView) && pathname === '/api/message/action')
      return ['relationship_state', 'block', 'remark', 'signature', 'pat_text', 'pat'].includes(body?.action);
    const authorized = CHAT_POST.get(pathname);
    return Boolean(authorized && (allChat || authorized.includes(detachedView)));
  }
  if (method !== 'GET') return false;
  let url;
  try { url = new URL(pathname, 'http://127.0.0.1'); } catch { return false; }
  const route = CHAT_GET.get(url.pathname);
  if (!route || !route[0](url.searchParams, [...url.searchParams.keys()])) return false;
  if (detachedView && url.pathname === '/api/health') return false;
  if (allChat) return true;
  // A detached page uses canonical same-service routes; fragments or path aliases grant nothing.
  if (pathname !== url.pathname + url.search) return false;
  const views = typeof route[1] === 'function' ? route[1](url.searchParams) : route[1];
  return views.includes(detachedView);
}
ipcMain.handle('chat:request', async (event, pathname, body, timeoutMs) => {
  const detachedView = detachedViewFromEvent(event);
  if (!fromChatPage(event) || typeof pathname !== 'string' || !allowedChatRequest(pathname, body ? 'POST' : 'GET', detachedView, body))
    return { ok: false, status: 403, data: { error: '请求未允许。' } };
  if (body && (typeof body !== 'object' || Array.isArray(body)))
    return { ok: false, status: 400, data: { error: '无效请求。' } };
  try {
    const token = new URL(agentEndpoint.url).searchParams.get('t');
    const response = await fetch(`${agentEndpoint.origin}${pathname}`, {
      method: body ? 'POST' : 'GET', redirect: 'error',
      headers: { 'X-Token': token, ...(body ? { 'Content-Type': 'application/json', ...(['/api/send','/api/composing'].includes(pathname) ? { Origin: agentEndpoint.origin } : {}) } : {}) },
      body: body ? JSON.stringify(body) : undefined,
      signal: AbortSignal.timeout(Math.max(1000, Math.min(120000, Number(timeoutMs) || 30000)))
    });
    const data = await response.json().catch(() => ({}));
    return { ok: response.ok, status: response.status, data };
  } catch (error) { return { ok: false, status: 0, data: { error: error.message || 'Agent 连接中断。' } }; }
});
ipcMain.handle('chat:copy-text', (event, text) => {
  if (!fromChatPage(event)) throw new Error('请求未允许。');
  if (typeof text !== 'string' || !text || text.length > 200000) throw new Error('没有可复制的内容。');
  clipboard.writeText(text);
  return true;
});
ipcMain.handle('chat:media-url', (event, filename) => {
  if (!(fromChat(event) || detachedViewFromEvent(event) === 'chat') || !agentEndpoint) throw new Error('请求未允许。');
  if (typeof filename !== 'string' || filename.length > 180 || !/^[A-Za-z0-9_.-]+$/.test(filename) || filename.includes('..'))
    throw new Error('无效的媒体文件名。');
  const token = new URL(agentEndpoint.url).searchParams.get('t');
  return `${agentEndpoint.origin}/media/${encodeURIComponent(filename)}?t=${encodeURIComponent(token)}`;
});
ipcMain.handle('chat:sticker-url', (event, filename) => {
  if (!(fromChat(event) || detachedViewFromEvent(event) === 'chat') || !agentEndpoint) throw new Error('请求未允许。');
  if (typeof filename !== 'string' || !/^[0-9a-f]{32}\.(png|jpg|gif|webp|svg)$/.test(filename)) throw new Error('无效的表情包文件名。');
  const token = new URL(agentEndpoint.url).searchParams.get('t');
  return `${agentEndpoint.origin}/sticker/${encodeURIComponent(filename)}?t=${encodeURIComponent(token)}`;
});
ipcMain.handle('chat:attachment-text', async (event, id) => {
  if (!(fromChat(event) || detachedViewFromEvent(event) === 'chat') || !/^[0-9a-f]{32}$/.test(id || ''))
    throw new Error('请求未允许。');
  const result = await endpointRequest(`/api/attachment-text?id=${encodeURIComponent(id)}`);
  if (typeof result.text !== 'string') throw new Error('无法读取这个文本附件。');
  return result.text;
});
ipcMain.handle('chat:open-attachment', async (event, id) => {
  if (!(fromChat(event) || detachedViewFromEvent(event) === 'chat') || !/^[0-9a-f]{32}$/.test(id || ''))
    throw new Error('请求未允许。');
  const result = await endpointRequest(`/api/attachment?id=${encodeURIComponent(id)}`);
  const attachment = result.attachment;
  if (!attachment || attachment.id !== id || attachment.kind !== 'attachment' ||
      attachment.view !== 'html' || attachment.mime !== 'text/html' ||
      typeof attachment.filename !== 'string' || !/^[0-9a-f]{32}\.[a-z0-9]{1,12}$/.test(attachment.filename) ||
      typeof attachment.name !== 'string' || attachment.name.length > 120 ||
      path.basename(attachment.name) !== attachment.name || attachment.name.includes('\\') ||
      attachment.name.includes('\0') || /[\x00-\x1f\x7f]/.test(attachment.name) ||
      !Number.isSafeInteger(attachment.size) || attachment.size < 1 || attachment.size > 5 * 1024 * 1024)
    throw new Error('附件信息无效。');
  const extension = path.extname(attachment.filename).toLowerCase();
  if (!['.html', '.htm'].includes(extension) || attachment.filename !== `${id}${extension}` ||
      path.extname(attachment.name).toLowerCase() !== extension)
    throw new Error('附件文件名无效。');
  const token = new URL(agentEndpoint.url).searchParams.get('t');
  const mediaUrl = `${agentEndpoint.origin}/media/${encodeURIComponent(id)}?t=${encodeURIComponent(token)}`;
  const response = await fetch(mediaUrl, { redirect: 'error', signal: AbortSignal.timeout(30000) });
  if (!response.ok) throw new Error('附件读取失败。');
  if (!response.body || typeof response.body[Symbol.asyncIterator] !== 'function')
    throw new Error('附件读取失败。');
  const chunks = [];
  let byteCount = 0;
  for await (const chunk of response.body) {
    const bytes = Buffer.from(chunk);
    byteCount += bytes.length;
    if (byteCount > 5 * 1024 * 1024) throw new Error('附件大小超过限制。');
    chunks.push(bytes);
  }
  if (byteCount !== attachment.size)
    throw new Error('附件大小与记录不一致。');
  const bytes = Buffer.concat(chunks, byteCount);
  const attachmentRoot = path.join(app.getPath('userData'), 'attachments');
  await fs.mkdir(attachmentRoot, { recursive: true });
  const rootStat = await fs.lstat(attachmentRoot);
  if (!rootStat.isDirectory() || rootStat.isSymbolicLink()) throw new Error('附件缓存目录不可用。');
  const attachmentDir = path.join(attachmentRoot, id);
  await fs.mkdir(attachmentDir, { recursive: true });
  const dirStat = await fs.lstat(attachmentDir);
  if (!dirStat.isDirectory() || dirStat.isSymbolicLink()) throw new Error('附件缓存目录不可用。');
  const destination = path.join(attachmentDir, attachment.name);
  const temporary = path.join(attachmentDir, `.${id}.${randomUUID()}.tmp`);
  try {
    await fs.writeFile(temporary, bytes, { flag: 'wx', mode: 0o600 });
    try {
      const existing = await fs.lstat(destination);
      if (!existing.isFile() || existing.isSymbolicLink()) throw new Error('附件缓存文件不可用。');
      await fs.rm(destination);
    } catch (error) {
      if (error.code !== 'ENOENT') throw error;
    }
    await fs.rename(temporary, destination);
    const saved = await fs.stat(destination);
    if (!saved.isFile() || saved.size !== bytes.length) throw new Error('附件缓存校验失败。');
    const openError = await shell.openPath(destination);
    if (openError) throw new Error(openError);
    return true;
  } finally {
    await fs.rm(temporary, { force: true }).catch(() => {});
  }
});
function broadcastChannel(channel, payload) {
  for (const win of [chat, ...detachedWindows.values()]) {
    if (win && !win.isDestroyed() && !win.webContents.isLoading()) {
      win.webContents.send(channel, payload);
    }
  }
}

const avatarMime = { '.png': 'image/png', '.jpg': 'image/jpeg', '.jpeg': 'image/jpeg', '.webp': 'image/webp', '.gif': 'image/gif' };
function avatarFile() {
  const ext = typeof settings.avatarExt === 'string' ? settings.avatarExt.toLowerCase() : '';
  return avatarMime[ext] ? { ext, mime: avatarMime[ext], path: path.join(app.getPath('userData'), `avatar${ext}`) } : null;
}

ipcMain.handle('chat:get-avatar', async event => {
  if (!fromChatPage(event)) return null;
  const stored = avatarFile();
  if (!stored) return null;
  try {
    const buf = await fs.readFile(stored.path);
    return `data:${stored.mime};base64,${buf.toString('base64')}`;
  } catch { return null; }
});
ipcMain.handle('chat:save-avatar', async (event, dataUrl) => {
  if (!fromChatPage(event) || typeof dataUrl !== 'string') throw new Error('请求未允许。');
  const match = dataUrl.match(/^data:(image\/(?:png|jpeg|webp|gif));base64,([A-Za-z0-9+/=]+)$/);
  if (!match) throw new Error('仅支持 PNG/JPG/WebP/GIF 头像图片。');
  const mime = match[1];
  const buf = Buffer.from(match[2], 'base64');
  if (!buf.length || buf.length > 8 * 1024 * 1024) throw new Error('头像超过 8MB');
  const ext = mime === 'image/jpeg' ? '.jpg' : `.${mime.split('/')[1]}`;
  await fs.mkdir(app.getPath('userData'), { recursive: true });
  // Write and switch the reference before deleting the old format: a failed write must not
  // leave settings.avatarExt pointing at a file that no longer exists.
  const target = path.join(app.getPath('userData'), `avatar${ext}`);
  const staging = `${target}.tmp`;
  await fs.writeFile(staging, buf);
  await fs.rename(staging, target);
  settings.avatarExt = ext;
  await save();
  for (const oldExt of Object.keys(avatarMime)) {
    if (oldExt !== ext) await fs.rm(path.join(app.getPath('userData'), `avatar${oldExt}`), { force: true });
  }
  const savedUrl = `data:${mime};base64,${buf.toString('base64')}`;
  broadcastChannel('avatar:changed', savedUrl);
  return savedUrl;
});
ipcMain.handle('chat:clear-avatar', async event => {
  if (!fromChatPage(event)) return false;
  for (const ext of Object.keys(avatarMime)) {
    await fs.rm(path.join(app.getPath('userData'), `avatar${ext}`), { force: true });
  }
  settings.avatarExt = null;
  await save();
  broadcastChannel('avatar:changed', null);
  return true;
});

ipcMain.handle('chat:save-theme', (event, theme) => {
  if (!fromChatPage(event) || !['light', 'dark', 'rose', 'gold', 'blue', 'night'].includes(theme)) return false;
  if (['rose', 'gold', 'blue', 'night'].includes(theme)) {
    settings.visualTheme = theme;
    settings.theme = theme === 'night' ? 'dark' : 'light';
  } else {
    settings.theme = theme;
    settings.visualTheme = theme === 'dark' ? 'night' : (settings.visualTheme === 'night' ? 'rose' : (settings.visualTheme || 'rose'));
  }
  saveSoon();
  broadcastChannel('theme:changed', { theme: settings.theme, visualTheme: settings.visualTheme });
  return true;
});
ipcMain.handle('chat:get-visual-theme', event => fromChatPage(event) ? { theme: settings.theme || 'light', visualTheme: settings.visualTheme || 'rose' } : null);
ipcMain.handle('chat:open-mcp-page', async (event, address) => {
  if (!(fromChat(event) || detachedViewFromEvent(event) === 'mcp') || typeof address !== 'string') return false;
  let url;
  try { url = new URL(address); } catch { return false; }
  const garden = url.href === 'https://galatea.abysslumina.com/';
  if (!garden && (url.protocol !== 'http:' || url.hostname !== '127.0.0.1' || url.username || url.password || url.pathname !== '/')) return false;
  const state = await endpointRequest('/api/mcp');
  if (garden) { if (!state.services?.some(item => item.id === 'galatea_garden')) return false; await shell.openExternal(url.href); return true; }
  const service = state.services?.find(item => item.managed === 'nowhere' && typeof item.observer_url === 'string'
    && new URL(item.observer_url).origin === url.origin);
  if (!service) return false;
  await shell.openExternal(url.href); return true;
});
ipcMain.handle('view:detach', async (event, view, point) => {
  if (!fromChatPage(event) || !VIEW_NAMES.has(view) || !point || !Number.isFinite(point.x) || !Number.isFinite(point.y)) return false;
  return createDetachedWindow(view, point);
});
ipcMain.handle('view:merge', (event, view) => detachedViewFromEvent(event) === view ? mergeDetachedWindow(view) : false);
ipcMain.handle('approval:open', event => fromChatPage(event) ? openApprovals() : false);
ipcMain.handle('approval:notify', (event, item) => fromChatPage(event) ? notifyApproval(item) : false);
ipcMain.handle('view:focus', (event, view, target) => {
  if (!fromChatPage(event) || !VIEW_NAMES.has(view)) return false;
  if (target !== undefined && (typeof target !== 'string' || !target || target.length > 200 ||
      (view === 'bookkeeping' ? target !== 'api_budget' : view === 'chat' ? target !== 'favorites' && (target.length !== 15 || !/^date:\d{4}-\d{2}-\d{2}$/.test(target)) :
        !['memory', 'workspace-events', 'brain-recall', 'instructions'].includes(view)))) return false;
  const detached = detachedWindows.get(view);
  const win = detached && !detached.isDestroyed() ? detached : chat;
  if (!win || win.isDestroyed()) return false;
  win.show(); win.focus();
  win.webContents.send('desktop:show-view', view, target);
  return true;
});
ipcMain.handle('view:get-pinned', (event, view) => {
  if (!fromChatPage(event) || !VIEW_NAMES.has(view)) return true;
  return settings.detachedPinned?.[view] !== false;
});
ipcMain.handle('view:set-pinned', (event, view, pinned) => {
  const win = detachedWindows.get(view);
  if (!fromChatPage(event) || !VIEW_NAMES.has(view) || !win || win.isDestroyed()) return false;
  const val = Boolean(pinned);
  settings.detachedPinned ||= {};
  settings.detachedPinned[view] = val;
  win.setAlwaysOnTop(val);
  saveSoon();
  win.webContents.send('view:pinned-state', val);
  return val;
});
// a notice about a calendar record opens it in whichever window shows the life page.
ipcMain.handle('life:open-record', (event, id) => {
  if (!fromChatPage(event) || typeof id !== 'string' || !/^[\w:.-]{1,120}$/.test(id)) return false;
  const life = detachedWindows.get('life');
  const target = life && !life.isDestroyed() ? life : chat && !chat.isDestroyed() ? chat : null;
  if (!target) return false;
  target.show(); target.focus(); target.webContents.send('desktop:open-life-record', id); return true;
});
// P2-2 review: the instruction chosen in a context window opens the same entry in whichever
// window shows the instructions page; the renderer only names an entry, never a URL or command.
ipcMain.handle('view:open-instruction', (event, id) => {
  if (!fromChatPage(event) || typeof id !== 'string' || !/^[\w:.-]{1,160}$/.test(id)) return false;
  const detached = detachedWindows.get('instructions');
  const target = detached && !detached.isDestroyed() ? detached : chat && !chat.isDestroyed() ? chat : null;
  if (!target) return false;
  target.show(); target.focus(); target.webContents.send('desktop:open-instruction', id); return true;
});
ipcMain.handle('view:states', event => fromChatPage(event) ? detachedViewNames() : []);
ipcMain.handle('window:control', (event, action) => {
  const source = detachedViewFromEvent(event);
  const win = fromChat(event) ? chat : detachedWindows.get(source);
  if (!win || win.isDestroyed()) return false;
  if (action === 'close' && source) { setTimeout(() => { if (!win.isDestroyed()) win.close(); }, 30); return false; }
  if (action === 'minimize' || action === 'close') win.minimize();
  else if (action === 'toggle-maximize') { if (win.isMaximized()) win.unmaximize(); else win.maximize(); }
  else if (action !== 'state') return false;
  return win.isMaximized();
});
ipcMain.on('desktop:collapse', event => { if (fromChat(event)) chat.minimize(); });
ipcMain.handle('chat:reconnect', event => reconnectChat(event));
ipcMain.on('desktop:expand', event => {
  if (!fromChat(event)) return;
  if (chat.isMaximized()) chat.unmaximize(); else chat.maximize();
});
async function quitAgent() {
  if (quitting) return;
  quitting = true;
  stopVoiceWake();
  try {
    await flushScreenPopWindows();
    if (!agentEndpoint) {
      const root = agentRoot() || adjacentAgentRoot();
      agentEndpoint = await readEndpoint(root);
    }
    if (agentEndpoint) await endpointRequest('/api/exit', 'POST', {});
  } catch (error) {
    // The Agent may already have stopped, or its exit response may be lost.
    // Never trap the user in the desktop shell when they explicitly chose exit.
    console.warn('VEIL Agent exit request failed; closing desktop shell:', error?.name || 'Error', error?.message || 'unknown error');
  } finally {
    app.quit();
  }
}
let voiceWakeChild = null, voiceWakeStopping = false, voiceWakePending = false;
let voiceWakeStatus = '语音唤醒已关闭';
function voiceWakeActive(child) {
  return voiceWakeChild === child && !voiceWakeStopping && !quitting;
}
function stopVoiceWake() {
  const child = voiceWakeChild;
  if (!child) return;
  voiceWakeStopping = true;
  child.stdin.end();
  child.kill();
  voiceWakeStatus = '语音唤醒已关闭';
  refreshTrayMenu();
}
async function sendWakeVoice(child, event, listeningText) {
  if (!voiceWakeActive(child)) return;
  const clientId = 'voice-wake-' + randomUUID(), endpoint = agentEndpoint;
  try {
    await endpointRequest('/api/composing', 'POST', { composing: true, client_id: clientId }, true);
    if (!voiceWakeActive(child) || agentEndpoint !== endpoint) return;
    const uploaded = await endpointRequest('/api/voice', 'POST', {
      mime: 'audio/wav', data: event.data, name: 'voice-wake.wav',
      duration: event.duration, send_first: true,
    });
    if (!voiceWakeActive(child) || agentEndpoint !== endpoint) return;
    const result = await endpointRequest('/api/send', 'POST', {
      text: '[voice message]', request_id: 'voice-send-' + uploaded.media.id,
      media: { id: uploaded.media.id },
    }, true);
    if (voiceWakeActive(child)) voiceWakeStatus = result.delivery_rejected ? '语音消息被拒收' : listeningText + '（上次已发送）';
  } catch {
    if (voiceWakeActive(child)) voiceWakeStatus = '语音发送结果未确认，请先查看聊天记录';
  } finally {
    if (agentEndpoint === endpoint)
      await endpointRequest('/api/composing', 'POST', { composing: false, client_id: clientId }, true).catch(() => {});
    refreshTrayMenu();
  }
}
async function startVoiceWake(mode) {
  if (voiceWakePending || voiceWakeChild || quitting || !agentEndpoint || process.env.VEIL_AGENT_DATA) return;
  voiceWakePending = true;
  refreshTrayMenu();
  try {
    const root = agentRoot();
    const profile = path.join(runtimeDataPath, 'voice-wake-profile.json');
    const python = path.join(root, '.deps', 'voice-wake', 'Scripts', 'python.exe');
    try { await fs.access(python); }
    catch { dialog.showErrorBox('语音唤醒', '请先在 VEIL 根目录运行 .venv\\Scripts\\python.exe scripts\\setup_voice_wake.py'); return; }
    if (mode === 'listen') {
      try { await fs.access(profile); }
      catch { dialog.showErrorBox('语音唤醒', '请先从托盘录入你的声纹。'); return; }
    } else {
      const answer = await dialog.showMessageBox({
        type: 'info', buttons: ['开始录入', '取消'], cancelId: 1,
        title: '录入声纹', message: '使用电脑默认麦克风。录入状态显示 0/3 后，分别说三句 3–5 秒的自然语句，句间停顿。',
        detail: '录入只保存本地声纹向量，不保存音频。录入中可以通过托盘停止。',
      });
      if (answer.response !== 0) return;
    }
    if (quitting || !agentEndpoint) return;
    const name = characterName();
    const child = spawn(python, ['-m', 'veil.server.voice_wake', mode, '--name', name,
      '--root', root, '--profile', profile, '--parent-pipe'],
    { cwd: root, windowsHide: true, stdio: ['pipe', 'pipe', 'ignore'], env: { ...process.env, PYTHONUTF8: '1' } });
    voiceWakeChild = child;
    voiceWakeStopping = false;
    child.stdin.on('error', () => {});
    voiceWakeStatus = '语音唤醒启动中';
    let enrolled = false, sendTail = Promise.resolve();
    const listeningText = '监听中 · Hey ' + name;
    const lines = createInterface({ input: child.stdout });
    lines.on('line', line => {
      if (!voiceWakeActive(child)) return;
      let event;
      try { event = JSON.parse(line); } catch { return; }
      if (event.kind === 'status') voiceWakeStatus = String(event.text);
      if (event.kind === 'enrolled' && mode === 'enroll') {
        enrolled = true;
        voiceWakeStatus = '声纹已录入，点击开启';
        void dialog.showMessageBox({ type: 'info', title: '语音唤醒', message: voiceWakeStatus });
      }
      if (event.kind === 'error') dialog.showErrorBox('语音唤醒', String(event.text));
      if (event.kind === 'voice' && mode === 'listen' && typeof event.data === 'string' && event.data) {
        voiceWakeStatus = '已唤醒，正在发送语音';
        sendTail = sendTail.then(() => sendWakeVoice(child, event, listeningText));
      }
      refreshTrayMenu();
    });
    const finished = () => {
      if (voiceWakeChild === child) {
        voiceWakeChild = null;
        voiceWakeStopping = false;
        voiceWakeStatus = enrolled ? '声纹已录入，点击开启' : '语音唤醒已关闭';
        refreshTrayMenu();
      }
    };
    child.once('error', () => { dialog.showErrorBox('语音唤醒', '启动失败。'); finished(); });
    child.once('exit', finished);
  } finally {
    voiceWakePending = false;
    refreshTrayMenu();
  }
}
async function forgetVoiceWake() {
  if (voiceWakePending || voiceWakeChild || quitting) return;
  voiceWakePending = true;
  refreshTrayMenu();
  try {
    const reply = await dialog.showMessageBox({ type: 'question', title: '删除声纹',
      message: '删除本机唤醒声纹？', buttons: ['删除', '取消'], cancelId: 1, defaultId: 1 });
    if (reply.response !== 0 || quitting) return;
    try { await fs.rm(path.join(runtimeDataPath, 'voice-wake-profile.json'), { force: true }); }
    catch { dialog.showErrorBox('语音唤醒', '声纹删除失败。'); return; }
    voiceWakeStatus = '声纹已删除';
  } finally {
    voiceWakePending = false;
    refreshTrayMenu();
  }
}
function refreshTrayMenu() {
  if (!tray || tray.isDestroyed()) return;
  const voiceItems = process.env.VEIL_AGENT_DATA ? [] : [
    { label: voiceWakeStatus, enabled: false },
    { label: '录入/更新唤醒声纹', enabled: Boolean(agentEndpoint) && !voiceWakeChild && !voiceWakePending, click: () => void startVoiceWake('enroll') },
    { label: '开启语音唤醒', enabled: Boolean(agentEndpoint) && !voiceWakeChild && !voiceWakePending, click: () => void startVoiceWake('listen') },
    { label: '停止语音唤醒', enabled: Boolean(voiceWakeChild), click: stopVoiceWake },
    { label: '删除本机声纹', enabled: !voiceWakeChild && !voiceWakePending, click: () => void forgetVoiceWake() },
    { type: 'separator' },
  ];
  tray.setContextMenu(Menu.buildFromTemplate([
    { label: '打开聊天', click: showChat },
    { label: '查看自主活动', click: showActivity },
    { label: '外观设置', click: showAppearance },
    { type: 'separator' }, ...voiceItems,
    { label: '完全退出（含后台 Agent）', click: quitAgent },
  ]));
}
function createTray() {
  tray = new Tray(nativeImage.createFromPath(path.join(__dirname, 'assets/pep.png')).resize({ width: 16, height: 16 }));
  refreshTrayMenu();
  tray.on('click', showChat);
  publishIdentity();
}


if (!process.env.VEIL_DESKTOP_TEST && !app.requestSingleInstanceLock()) app.quit();
else {
  app.on('second-instance', () => { if (app.isReady()) void showChat(); });
  app.whenReady().then(async () => {
    let needsSave = false;
    try { Object.assign(settings, JSON.parse(await fs.readFile(settingsPath(), 'utf8'))); }
    catch {
      if (app.isPackaged) {
        try {
          const legacy = path.join(path.dirname(process.execPath), 'data', 'desktop.json');
          Object.assign(settings, JSON.parse(await fs.readFile(legacy, 'utf8')));
          needsSave = true;
        } catch {}
      }
    }
    if (needsSave) await save().catch(() => {});
    const { session } = require('electron');
    session.defaultSession.setPermissionRequestHandler((contents, permission, callback, details) =>
      callback(canRequestChatMedia(contents, permission, details)));
    session.defaultSession.setPermissionCheckHandler((contents, permission, _origin, details) =>
      canCheckChatMedia(contents, permission, details));
    createTray();
    await showChat();
    startScreenPopPolling();
  });
  app.on('before-quit', event => {
    quitting = true;
    stopVoiceWake();
    if (screenPopPollTimer) clearInterval(screenPopPollTimer);
    if (quitFlushStarted || !screenPopWindows.size) return;
    event.preventDefault();
    quitFlushStarted = true;
    void flushScreenPopWindows().finally(() => app.quit());
  });
  app.on('window-all-closed', () => app.quit());
}
module.exports = { canRequestChatMedia, canCheckChatMedia };
